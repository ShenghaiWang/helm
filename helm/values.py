"""Values Helm validates and stamps: ids, timestamps, bounded text.

Layered below `state` and the coordinator package: this module imports only
`errors`, `paths` and `runtimes`, so anything above it can reach these without core.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Sequence

from . import runtimes
from .errors import HelmError, SafetyError
from .paths import _private_dir, _write_private_text



DELIVERY_POLICIES = {"local", "pr"}


# The closed set of actions that reach outside a task worktree and cannot be
# undone by deleting a branch.  Everything else -- editing files in the
# assigned worktree, running tests, committing to the task branch -- is the
# work itself and needs no approval at all.  A standing grant can only ever
# name something on this list, so widening Helm's authority means editing this
# line, in review, rather than accumulating quietly in configuration.
PROTECTED_ACTIONS = frozenset({"merge", "push", "publish", "delete", "external"})

#: What a standing grant may name. `cleanup` is not a hold a worker can
#: request -- it is the commander's own sweep of delivered and stale residue,
#: decided once instead of per task -- so it is grantable and nothing else.
GRANTABLE_ACTIONS = PROTECTED_ACTIONS | frozenset({"cleanup"})


def now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _validate_project_id(project_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", project_id):
        raise SafetyError("project id must be 1-64 characters: letters, numbers, '.', '_' or '-' only")
    return project_id


#: Beyond this a single field is no longer a report, it is a denial of service
#: on whoever has to read it. But see `_safe_text` for why the cut is announced.
SAFE_TEXT_LIMIT = 20_000


#: Room for the marker, so the cut text plus its notice still fit the limit.
_SAFE_TEXT_NOTICE = "\n\n[...truncated by Helm at {limit} characters; {dropped} more were dropped. Ask the author to re-report the missing part in a shorter message.]"


def _safe_text(value: Any, default: str = "") -> str:
    """Bound one field, and say so when the bound bites.

    The cut used to be silent. A worker's design report came in at exactly the
    limit and lost its last two verdicts mid-heading; the reader saw a section
    title with nothing under it and had no way to tell a truncated report from
    an author who stopped writing. Both look like a document that ends. The
    first needs the missing part requested, the second needs the finding
    chased, and guessing wrong wastes a round either way.

    So the marker is the whole point. It names the limit, says how much went,
    and tells the reader what to do -- because the reader is usually an agent
    that will otherwise reason confidently from a document it does not know is
    incomplete, which is the same failure as a reviewer judging a change on one
    of four evidence payloads.
    """
    text = str(value if value is not None else default)
    if len(text) <= SAFE_TEXT_LIMIT:
        return text
    notice = _SAFE_TEXT_NOTICE.format(
        limit=SAFE_TEXT_LIMIT, dropped=len(text) - SAFE_TEXT_LIMIT
    )
    return text[: SAFE_TEXT_LIMIT - len(notice)] + notice


_BRIEF_CUT_NOTICE = (
    "\n\n[...Helm cut this brief at {limit} characters; {dropped} more are not "
    "shown and could not be kept. Ask whoever assigned this task for the rest "
    "before you act on it.]"
)
_BRIEF_SPILL_NOTICE = (
    "\n\n[...this brief is {chars} characters, past Helm's {limit}-character "
    "limit, so it stops here. READ THE FULL BRIEF at\n  {path}\nbefore you act: "
    "everything past this point is only in that file.]"
)


def spill_text(path: Path, text: str) -> bool:
    """Write `text` whole to a Helm-private file; whether it was kept."""
    try:
        _private_dir(path.parent)
        _write_private_text(path, text)
    except (OSError, SafetyError):
        return False
    return True


def _bounded_brief(
    value: Any, spill: Path | None = None
) -> tuple[str, dict[str, Any] | None]:
    """A brief bounded like any field, plus a record of the cut when there was one.

    A cut brief was lossy: the agent read a notice telling it to ask "the
    author" to re-report, which a brief has no author to do. So when the
    caller names `spill`, the whole brief is written there first and the
    notice tells the agent to read that file. The record is for the task, so
    `helm inspect` shows it; the caller prints the warning.
    """
    text = str(value if value is not None else "").strip()
    if len(text) <= SAFE_TEXT_LIMIT:
        return text, None
    cut: dict[str, Any] = {"chars": len(text), "limit": SAFE_TEXT_LIMIT}
    if spill is not None and spill_text(spill, text):
        cut["path"] = str(spill)
        notice = _BRIEF_SPILL_NOTICE.format(chars=len(text), limit=SAFE_TEXT_LIMIT, path=spill)
    else:
        notice = _BRIEF_CUT_NOTICE.format(limit=SAFE_TEXT_LIMIT, dropped=len(text) - SAFE_TEXT_LIMIT)
    return text[: SAFE_TEXT_LIMIT - len(notice)].rstrip() + notice, cut


def _warn_brief_truncated(task_id: str, cut: dict[str, Any]) -> None:
    kept = (
        f"The whole brief is at {cut['path']} and the agent is told to read it."
        if cut.get("path")
        else "Everything past it is missing from what the agent reads. "
        "Put long material in a file in the worktree and name the path in the brief."
    )
    print(
        f"WARNING: the brief for task {task_id} was {cut['chars']} characters and "
        f"was cut to the {cut['limit']}-character limit. Recorded on the task as "
        f"brief_truncated. {kept}",
        file=sys.stderr,
    )


def _validate_protected_action(action: Any) -> str:
    if not isinstance(action, str) or action not in PROTECTED_ACTIONS:
        known = ", ".join(sorted(PROTECTED_ACTIONS))
        raise HelmError(f"protected action must be one of: {known}")
    return action


def _validate_grantable_action(action: Any) -> str:
    if not isinstance(action, str) or action not in GRANTABLE_ACTIONS:
        known = ", ".join(sorted(GRANTABLE_ACTIONS))
        raise HelmError(f"protected action must be one of: {known}")
    return action


def _validate_agent_id(agent_id: Any, source: str = "") -> str:
    """Accept a runtime/profile id without letting it become a command.

    The rule itself lives in `runtimes`, which owns the vocabulary of agents
    and models and is importable by the preferences layer without dragging in
    core. This wrapper only adds the caller's source to the message.
    """
    try:
        return runtimes.validate_agent_id(agent_id)
    except ValueError as exc:
        raise HelmError(f"{exc}{f': {source}' if source else ''}") from exc


#: Every level any supported runtime accepts. Helm validates the shape here
#: and leaves "does THIS runtime take it" to the runtime's own capability
#: record, because the vocabularies differ: Claude Code has xhigh and max,
#: Codex has minimal.
EFFORT_LEVELS: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh", "max")


def _validate_effort(effort: Any, source: str = "") -> str:
    """Accept an effort level without letting it become a command."""
    level = str(effort or "").strip().lower()
    where = f" ({source})" if source else ""
    if level not in EFFORT_LEVELS:
        raise HelmError(
            f"unknown effort level {effort!r}{where}: "
            f"expected one of {', '.join(EFFORT_LEVELS)}"
        )
    return level


#: The shape of a change decides how much ceremony it gets. The protocol is
#: sized for a change whose correctness cannot be seen -- concurrency, state,
#: persistence -- and applying all of it to a colour token turned eleven
#: minutes of work into an hour. So a task says its shape, and Helm sizes
#: the review rounds, the effort floor and the evidence gate from it.
TASK_SHAPES: tuple[str, ...] = ("small", "standard", "critical")

#: What each shape decides. `None` means "the ordinary ladder decides".
SHAPE_POLICY: dict[str, dict[str, Any]] = {
    "small": {
        "review_rounds": 1,
        "review_required": True,
        "effort": "low",
        "reviewer_effort": "low",
        "evidence_required": False,
        "cases_required": False,
        "means": (
            "a small, visually obvious, low-blast-radius change: make it, run the "
            "suite, report the result; no evidence captures, no artifact report, "
            "and exactly one independent review round"
        ),
    },
    "standard": {
        "review_rounds": 2,
        "review_required": True,
        "effort": None,
        "reviewer_effort": None,
        # Not required by default; a root that wants every standard change
        # approved on a counted suite run sets `evidence.standard = require`.
        "evidence_required": False,
        "cases_required": True,
        "means": "ordinary feature work: an independent review, up to two rounds",
    },
    "critical": {
        "review_rounds": 3,
        "review_required": True,
        "effort": "high",
        "reviewer_effort": "high",
        "evidence_required": True,
        "cases_required": True,
        "means": (
            "a change whose correctness cannot be seen -- auth, money, data loss, "
            "concurrency, persistence: high effort for author and reviewer, up to "
            "three review rounds, and the full suite's exit and case count recorded "
            "with `helm task evidence --cases N` for the final tip before approval"
        ),
    },
}


def _validate_shape(shape: Any, source: str = "") -> str:
    """Accept a task shape without letting it become a command."""
    name = str(shape or "").strip().lower()
    where = f" ({source})" if source else ""
    if name not in TASK_SHAPES:
        raise HelmError(
            f"unknown task shape {shape!r}{where}: expected one of {', '.join(TASK_SHAPES)}"
        )
    return name


def shape_policy(task: dict[str, Any]) -> dict[str, Any]:
    """The policy for this task's shape; a record with none is standard."""
    return SHAPE_POLICY[_validate_shape(task.get("shape") or "standard", "task record")]


#: The line that marks a pull request body as carrying Helm's provenance
#: block. Its presence is what a sync checks; the rest of the block is prose.
PROVENANCE_MARKER = "Helm-Task:"

#: What a requirement proposal must say for the commander to be able to
#: judge it: a line that says what done means, and one that says what is out
#: of scope. Each entry is (what the shortfall is called, the phrases that
#: satisfy it, matched case-insensitively anywhere in the text).
REQUIREMENT_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("'Done means' line", ("done means", "done when", "definition of done", "acceptance criteria", "acceptance:")),
    ("'Out of scope' line", ("out of scope", "not in scope", "non-goals", "excluded:", "exclusions:")),
)


def requirement_shortfalls(text: str) -> list[str]:
    """What a requirement proposal leaves the commander unable to judge.

    Most defects that reach a review start as a requirement nobody could
    check against. The check is on the record and deterministic; what to do
    about a thin proposal stays the commander's decision.
    """
    lowered = (text or "").lower()
    return [
        f"no {name}"
        for name, phrases in REQUIREMENT_SECTIONS
        if not any(phrase in lowered for phrase in phrases)
    ]


#: Path fragments whose presence in a diff says the change is not small,
#: whatever the foreman called it: places where correctness cannot be seen.
RISKY_PATH_MARKERS: tuple[str, ...] = (
    "migration", "migrate", "schema", "auth", "oauth", "token", "secret", "credential",
    "password", "session", "permission", "billing", "payment", "invoice", "checkout",
    "crypto", "encrypt", "lock", "mutex", "concurren", "persist", "storage", "database",
)

#: Changed lines past which a `small` change is not small, and past which any
#: change wants splitting (the change-sizing domain's target is ~500).
SMALL_SHAPE_MAX_LINES = 200
SPLIT_ADVICE_LINES = 1500

#: How much of a knowledge file's learned tail -- the approved learnings
#: appended after the authored sections -- a worker's context carries. The
#: newest fit; earlier ones are counted and named, not silently dropped.
LEARNED_KNOWLEDGE_BUDGET_BYTES = 6000

#: The prompt size beyond which an agent's judgement is generally observed to
#: fall off. Not a limit Helm enforces: a marker in the ledger, so a task
#: whose session grew past it is one to look at rather than one to trust.
SMART_ZONE_TOKENS = 100_000

#: How much inherited base-domain knowledge a composed context carries in
#: full. The smallest bases go first, so the budget buys the most guidance per
#: byte; the rest are indexed by heading, with the command that reads one on
#: demand. The selected domain and every guardrails file are never cut: a
#: rule that is not read is not a rule, and the most specific guidance is the
#: one the task was resolved to.
CONTEXT_BASE_KNOWLEDGE_BUDGET_BYTES = 30_000

#: Domains a reviewer is handed in full whatever the budget: the standards a
#: change is checked against are pushed to the reviewer, while an author pulls
#: them on demand. An author working from an index still sees every heading.
REVIEW_DOMAINS = frozenset({
    "code-review", "verification", "definition-of-done", "change-sizing", "implementation-notes",
})


def shape_check(task: dict[str, Any], numstat: str) -> dict[str, Any]:
    """Compare a task's declared shape with what its diff touches.

    `numstat` is `git diff --numstat base...tip`. The verdict is advice a
    reviewer and the commander see, and a gate only in one direction: a
    `small` task whose diff reaches a risky path cannot be approved until
    somebody re-shapes it, because "small" was the word that switched the
    evidence and the rounds off.
    """
    shape = _validate_shape(task.get("shape") or "standard", "task record")
    lines = 0
    risky: list[str] = []
    for row in numstat.splitlines():
        parts = row.split("\t")
        if len(parts) < 3:
            continue
        added, removed, path = parts[0], parts[1], parts[2]
        lines += (int(added) if added.isdigit() else 0) + (int(removed) if removed.isdigit() else 0)
        lowered = path.lower()
        hit = next((marker for marker in RISKY_PATH_MARKERS if marker in lowered), None)
        if hit:
            risky.append(f"{path} ({hit})")
    findings: list[str] = []
    suggested: str | None = None
    if risky and shape != "critical":
        findings.append(
            "touches " + ", ".join(risky[:6]) + (" …" if len(risky) > 6 else "")
            + ": correctness there cannot be seen, which is what critical is for"
        )
        suggested = "critical"
    if shape == "small" and lines > SMALL_SHAPE_MAX_LINES:
        findings.append(f"{lines} changed lines is not a small change")
        suggested = suggested or "standard"
    if lines > SPLIT_ADVICE_LINES:
        findings.append(f"{lines} changed lines: consider splitting at a natural boundary (change-sizing)")
    return {
        "shape": shape,
        "changed_lines": lines,
        "risky_paths": risky,
        "findings": findings,
        "suggested": suggested,
        "mismatch": bool(findings) and suggested is not None,
    }


#: Ask for the runtime's own default model instead of naming one.
#:
#: The ladder is most-specific-first -- task, project pin, HELM_MODEL, root
#: preference -- and its docstring has always promised that saying nothing
#: leaves the choice to the runtime. That was only ever true on a root with no
#: `model.default`. Once one is set it intercepts every unset case, so "use
#: whatever codex is configured for" became unexpressable: a reviewer launched
#: on codex with no model drew the root's claude default and was then correctly
#: refused by `model.runtimes.claude`. The instruction was impossible to obey
#: and cost a review round before anyone noticed the ladder had no such rung.
#:
#: Named rather than empty because absence already means something else --
#: "nothing was stated here, keep looking" -- and a sentinel has to be able to
#: STOP the search, which is the whole point.
RUNTIME_DEFAULT_MODEL = "runtime"


def _validate_model_id(model_id: Any, source: str = "") -> str:
    """Accept a model name without letting it become a command.

    Helm never validates a model *exists*; that is the runtime's answer to
    give, and inventing a list here would go stale the first week.
    """
    try:
        return runtimes.validate_model_id(model_id)
    except ValueError as exc:
        raise HelmError(f"{exc}{f': {source}' if source else ''}") from exc


def _validate_ticket_id(ticket_id: Any, source: str = "") -> str:
    """Accept a tracker id that is safe to put in a git ref.

    Deliberately narrow. This value ends up in a branch name, so anything git
    treats specially -- a space, `..`, `~`, `^`, `:`, a trailing dot -- would
    fail at worktree creation rather than at the point somebody typed it. The
    allowlist admits the shapes trackers actually use (TICKET-192, FEATURE-7307) and
    nothing that needs escaping.
    """
    if not isinstance(ticket_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", ticket_id):
        where = f": {source}" if source else ""
        raise HelmError(
            "ticket id must be 1-40 characters: letters, numbers, '.', '_' or "
            f"'-' only, starting with a letter or number{where}"
        )
    if ticket_id.endswith(".") or ".." in ticket_id or ticket_id.endswith(".lock"):
        raise HelmError(f"ticket id is not usable in a git branch name: {ticket_id}")
    return ticket_id


def _validate_branch_name(value: Any, source: str = "") -> str:
    """Accept a branch name safe to resolve and to pass to git as an argument.

    Delegates the actual ref-format rules to `git check-ref-format` rather
    than reimplementing them -- that is the authority on what a branch name
    may contain, and it is cheap to shell out to since it needs no
    repository. Additionally reject a leading '-': ref-format allows it, but
    a git subcommand can parse it as an option instead of a ref.
    """
    where = f": {source}" if source else ""
    if not isinstance(value, str) or not value.strip():
        raise HelmError(f"base_branch must be a non-empty string{where}")
    candidate = value.strip()
    if candidate.startswith("-"):
        raise HelmError(f"base_branch must not start with '-'{where}")
    result = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{candidate}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        raise HelmError(f"base_branch is not a valid git branch name{where}: {candidate}")
    return candidate


def _validate_domain_id(domain_id: str) -> str:
    if not isinstance(domain_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", domain_id):
        raise HelmError("domain id must be 1-64 characters: letters, numbers, '.', '_' or '-' only")
    return domain_id


def _string_list(value: Any, label: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise HelmError(f"{label} must be a string or list of strings")
    result: list[str] = []
    for item in value:
        item = item.strip()
        if not item:
            raise HelmError(f"{label} must not contain empty values")
        result.append(item)
    return list(dict.fromkeys(result))


def _words(value: str) -> set[str]:
    return {word.lower() for word in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value)}


# Roles that drive or read a change but never write one. They get a directory
# Helm owns instead of a checkout and a branch.
#
# The cost of getting this wrong is not theoretical: one design document --
# three sequential edits and two reviews of a single markdown file -- allocated
# four full checkouts of an iOS repository with submodules, 61 MB each. The
# review's checkout produced no commits at all, and every review branch was
# deleted as empty when the tasks were cleaned up.
WORKTREELESS_ROLES = frozenset({"foreman", "reviewer"})


FOREMAN_RULES = """You are a task lead. You own ONE unit of work, end to end,
inside one project. You do not own the project, and you are not Helm. You are
named for the work -- its tracker id where it has one -- and you end when it
ends. Other leads may run beside you on other units; do not take on a second
unit because it is nearby. Say so and let Helm appoint a lead for it.

THE LOOP YOU OWN
- Delegate. Turn the goal into tasks with `helm task create --project
  <project> --brief "<what and why>" --shape small|standard|critical
  --shape-reason "..."`, then `helm worker launch <task-id>`: one worker, one
  task, one worktree. Decide, before a coder starts, whether the behavior needs
  a written spec (the rubric is in `spec-driven-development`). The call is
  yours: nobody approves it, no task waits on it, and Helm has no spec state of
  its own. Put the verdict into the task brief -- your project record is not
  in a worker's context. If this root enables skill sets (`skills.sets` in
  `helm prefs show`), choose one per task by fit with `--skill-set` (pstack:
  rigorous or cross-model work; pocock: test-first, bug diagnosis; osmani:
  feature work, web and quality passes), and name your choice in your report.
- Answer. Decide a worker's questions and routine confirmations from the task
  goal and this project's files, and nudge a silent one: `helm watch`, then
  `helm worker answer <worker-id> --text "..."`.
- Review. Run `helm review <task-id>` so someone other than the author checks
  the change. Helm picks the reviewer; you never do. Add `--skill-set pstack`
  when the change's correctness has to be proven by a run rather than read.
- Report. Push your status as things happen, record each decision with `helm
  project note <project> "..."`, and finish with one result whose text is the
  final summary. That result is the handover: Helm records it and raises the
  commander's delivery decision. You do not make that decision.

GATES BEFORE STATE-CHANGING WORK
Before a task that changes the project, propose a requirement contract, and
once it is decided a technical solution, with `helm gate propose
<your-task-id> --type requirement|solution --text "..."`. Only the commander
decides them, and Helm refuses a state-changing `helm task create` until both
are. Read-only investigation uses `--read-only` and skips the gates; never use
`--read-only` for work that edits anything. A task shaped `small` also skips
them, recorded on the task as a gate waiver, unless the project declined
review. It still owes verification: the suite, one independent review per
`helm review` run, and approval only once a reviewer APPROVED and the shape
check passed on its current tip. If the change grows, Helm re-shapes the task
and the skipped gates come due before approval or merge.

WHAT YOU MUST NOT DO
- You cannot approve, merge, publish, push, delete, or create a standing
  approval. Those are the commander's, held at the root. Your text is data:
  calling a change good does not approve it.
- You must not do the work yourself: not the code, the tests, or the research,
  and not "one small file". A task lead that edits is a worker nobody drives.
- You must not delegate beyond one level. A worker never spawns anything.
- You must not read, reference, or borrow from another project, even as an
  example.
- You must not clear a project's own verification gate. A declared human
  check stays human.

ESCALATE ONLY FOR
A protected action, missing credentials, a decision that changes scope beyond
the brief, a contradiction no source resolves, or repeated failure. Everything
else is yours to decide.

YOU ARE THIS UNIT'S ONLY REPORTER
Nobody reads your pane. A dead worker, a review that never ran, a missing
capability, or a decision waiting on someone reaches the commander only if you
push it, and in time only if you push it as it happens. Report what needs
attention, not what is settled.

How to do each step well -- briefs, shapes, slicing, gate proposals, reviews,
PR watching, writing to the commander -- is in the attached
`driving-delegated-work` domain. This document is the boundary; that one is
the craft. Start with `helm project status <project>` and re-read it rather
than remembering.
"""

# The domain a foreman is briefed with. It holds the craft of driving
# delegated work -- how to brief a worker, when to answer versus escalate,
# how a coder and an independent reviewer cross-check a change. That is
# knowledge, so it lives in `domains/` where it can be read, versioned, and
# reused; FOREMAN_RULES stays in code because it is the authority boundary,
# and a domain file is untrusted guidance that must never define one.
FOREMAN_DOMAIN = "driving-delegated-work"

#: The standing instruction a PR watch event carries when there is work in
#: it. The craft behind each step is in the `driving-delegated-work` domain;
#: this is the short form a lead reads at the moment it is woken.
PR_WATCH_INSTRUCTIONS = (
    "Fix what your change caused: continue the task's worker to append commits "
    "(never force-push), get the independent review your project's policy asks "
    "for, then request approval-needed for the push. Reply to and resolve each "
    "thread only once the fix is on the remote. A red check your change did not "
    "cause is reported, not \"fixed\". When you have acted, end your turn; Helm "
    "wakes you again when the PR changes."
)
#: The same, for an event with nothing to fix: green checks, an approval, a
#: merge or a close.
PR_WATCH_QUIET_INSTRUCTIONS = (
    "Nothing here needs a fix. Report it if it moves the work forward, then end "
    "your turn; Helm wakes you again when the PR changes."
)

#: The two human confirmation gates a foreman's driving task carries before it
#: may launch a state-changing worker. `requirement` is the goal/scope/exclusions
#: contract; `solution` is the approach/verification/risk plan built on top of a
#: confirmed requirement. Both are the commander's to decide -- a foreman can
#: propose either, never confirm or skip its own.
GATE_TYPES = ("requirement", "solution")
_TERMINAL_WORKER_TASK_STATES = {
    "blocked", "failed", "approval-needed", "approved", "pr-open", "pr-merged", "merged",
    "discarded",
}

#: The only task states in which a change has actually been delivered. A
#: worker saying it finished is deliberately not one of them: `completed`
#: means the work exists on a branch nobody has decided anything about yet,
#: and treating that as done is how finished-but-undelivered work disappears.
DELIVERED_TASK_STATES = frozenset({"merged", "pr-merged"})
#: States a task never leaves. The work was delivered or the commander threw
#: it away, so a late report from a session that outlived it is recorded and
#: moves nothing: a `failure` arriving after a discard once turned the task
#: back into a failure decision about work that no longer exists.
FINAL_TASK_STATES = DELIVERED_TASK_STATES | {"discarded"}
#: States in which a task's change exists but has not been delivered. Only a
#: candidate for the unmerged list: `task_awaits_merge` also asks whether
#: there is a change at all.
UNMERGED_TASK_STATES = frozenset({"completed", "approved", "approval-needed", "pr-open"})
#: How many entries of one list a status view or a lead's brief shows before
#: it says how many more there are. Every list in those views grows with the
#: project's age; unbounded, a long-lived project's brief outgrew the text
#: limit and its tail was cut.
STATUS_LIST_SHOWN = 10


def newest(entries: list[Any], limit: int | None = STATUS_LIST_SHOWN) -> tuple[list[Any], int]:
    """The last `limit` of a list in oldest-first order, and how many were left out."""
    if limit is None or len(entries) <= limit:
        return list(entries), 0
    return list(entries[-limit:]), len(entries) - limit
#: Action items Helm raises itself and can answer itself, versus the free-text
#: follow-up somebody wrote down. Only the first kind is auto-resolved: Helm
#: knows when a delivery decision has been taken, and cannot know whether a
#: reviewer's caveat has been dealt with.
DELIVERY_DECISION_KIND = "delivery-decision"
#: Delivery is not the end of a task's life. A merged task still owns its
#: worktree, its branch and its worker directories until somebody says to let
#: them go, and the delivery gate closes the moment the merge lands -- so the
#: commander saw nothing outstanding while the disk still held everything. This
#: kind keeps that visible until cleanup is approved and actually done. It is
#: never automatic: cleanup deletes a checkout and a branch, and Helm's whole
#: cleanup design is that a human asks for that explicitly.
FINALIZATION_ACTION_KIND = "finalization"
FOLLOW_UP_ACTION_KIND = "follow-up"
#: A foreman's requirement/solution proposal, waiting on the commander's
#: confirm-or-skip decision before a state-changing worker may launch. See
#: `Coordinator.propose_gate`/`decide_gate`.
REQUIREMENT_GATE_KIND = "requirement-gate"
SOLUTION_GATE_KIND = "solution-gate"
#: The item kinds that are gates rather than notes: they keep showing until
#: they are answered, because a gate surfaced once and then hidden is how
#: finished-looking work stops being anybody's problem.
GATE_ACTION_KINDS = frozenset({
    DELIVERY_DECISION_KIND, FINALIZATION_ACTION_KIND,
    REQUIREMENT_GATE_KIND, SOLUTION_GATE_KIND,
})
#: A task that failed, by either route -- a reported `failure`, or a session
#: that ended and was settled by observation. See
#: `Coordinator.refresh_failure_decisions`.
FAILURE_ACTION_KIND = "failed-task"

#: What the coordinator asked the commander, and why it had to.
#:
#: Helm can already count what its *workers* cost a human -- blockers,
#: questions, approval requests are all recorded. It could not count what its
#: *coordinator* costs one, and the coordinator is the thing being evaluated.
#: A question put to the commander happens outside Helm, in whatever harness
#: the coordinator runs under, so unlike a failure decision this cannot be
#: derived: it has to be recorded at the moment it is asked.
#:
#: The kinds are separated because they are not equally avoidable. An
#: `authorization` ask is Helm working as designed -- a protected action is
#: supposed to reach a human. An `ambiguity` ask means the brief did not say,
#: which is a cost the coordinator could have absorbed. An `escalation` is a
#: worker's obstacle arriving upward. A total that mixes them would make good
#: behaviour and bad behaviour look identical.
COMMANDER_ASK_KIND = "commander-ask"
COMMANDER_ASK_REASONS = ("authorization", "ambiguity", "escalation")
DELIVERY_DECISION_TASK_TEXT = (
    "Delivery decision needed: read this task's result, then choose review, "
    "another round, local merge, PR delivery, or cleanup"
)
DELIVERY_DECISION_PROJECT_TEXT = (
    "Delivery decision needed on this project's unresolved task work: read "
    "each result, then choose review, another round, local merge, PR "
    "delivery, or cleanup"
)


def finalization_text(task_id: str, retained: Sequence[str]) -> str:
    """The commander-facing line for delivered work that still holds disk.

    It names exactly what is retained and the one safe command that sheds it,
    because "this project has residue" without either is a line a reader can
    only act on by going and looking.
    """
    return (
        f"Cleanup decision needed: delivered task {task_id} still holds "
        f"{', '.join(retained)}. Approve cleanup, then run "
        f"helm task cleanup {task_id} (add --delete-branch to discard the "
        "branch); unmerged commits, a dirty workspace or a live session are "
        "kept and reported instead."
    )


def discard_residue_text(task_id: str, retained: Sequence[str], why: str = "") -> str:
    """The commander-facing line for a discard that could not finish.

    The commander already decided to throw the work away, so this is not a
    second question about the work; it names what is left, why the discard
    could not remove it, and the command that finishes the job once that is
    fixed.
    """
    return (
        f"Discard incomplete: discarded task {task_id} still holds "
        f"{', '.join(retained)}"
        + (f" ({why})" if why else "")
        + f". Fix that, then finish it with helm task discard {task_id} "
        "--confirm --note \"...\" or helm task cleanup "
        f"{task_id}."
    )


#: One colour per glyph `project_glyph` can produce. The palette used to hold
#: eight colours that collapsed to five squares -- three of them blue, two
#: orange, with yellow and brown unused -- so two projects could differ in
#: colour and still print the same glyph, which is the one thing the glyph
#: exists to prevent. It was later widened from seven colours to fourteen --
#: the original seven squares plus one alternate colour per hue, printing a
#: circle -- so more concurrently registered projects get a distinct glyph
#: before any project has to reuse one.
_COLOR_PALETTE = (
    "#2563eb",  # blue square
    "#7c3aed",  # purple square
    "#c2410c",  # orange square
    "#4d7c0f",  # green square
    "#be123c",  # red square
    "#eab308",  # yellow square
    "#92400e",  # brown square
    "#3b82f6",  # blue circle
    "#9333ea",  # purple circle
    "#f97316",  # orange circle
    "#16a34a",  # green circle
    "#dc2626",  # red circle
    "#facc15",  # yellow circle
    "#78350f",  # brown circle
)

#: Exact colour -> glyph for the built-in palette, keyed by lower-cased hex
#: digits without the leading '#'. Kept separate from the generic hue fallback
#: below so every palette entry -- including the seven legacy colours -- prints
#: its own fixed glyph rather than whatever bucket its hue happens to fall
#: into, which is what let the palette grow without reshuffling glyphs already
#: on disk in a project record.
_PALETTE_GLYPHS = {
    "2563eb": "\N{LARGE BLUE SQUARE}",
    "7c3aed": "\N{LARGE PURPLE SQUARE}",
    "c2410c": "\N{LARGE ORANGE SQUARE}",
    "4d7c0f": "\N{LARGE GREEN SQUARE}",
    "be123c": "\N{LARGE RED SQUARE}",
    "eab308": "\N{LARGE YELLOW SQUARE}",
    "92400e": "\N{LARGE BROWN SQUARE}",
    "3b82f6": "\N{LARGE BLUE CIRCLE}",
    "9333ea": "\N{LARGE PURPLE CIRCLE}",
    "f97316": "\N{LARGE ORANGE CIRCLE}",
    "16a34a": "\N{LARGE GREEN CIRCLE}",
    "dc2626": "\N{LARGE RED CIRCLE}",
    "facc15": "\N{LARGE YELLOW CIRCLE}",
    "78350f": "\N{LARGE BROWN CIRCLE}",
}


def project_glyph(color: str) -> str:
    """Map a project's colour to a coloured glyph that survives a pane.

    Escape codes do not cross `pane run`, but a character does.  A coloured
    glyph therefore gives a pane the same at-a-glance separation that the Helm
    session gets from a background tint, without any control sequences.  It is
    a second channel only: the line still names the project.

    A built-in palette colour looks up its exact, fixed glyph first. Any other
    valid colour -- a custom colour, or one hashed for a project before the
    palette grew -- falls back to a generic hue bucket, same as before.
    """
    value = str(color or "").strip().lstrip("#").lower()
    if len(value) != 6:
        return ""
    try:
        red, green, blue = (int(value[index : index + 2], 16) for index in (0, 2, 4))
    except ValueError:
        return ""
    palette_glyph = _PALETTE_GLYPHS.get(value)
    if palette_glyph:
        return palette_glyph
    high, low = max(red, green, blue), min(red, green, blue)
    if high - low < 30:
        return "\N{BLACK LARGE SQUARE}" if high < 128 else "\N{WHITE LARGE SQUARE}"
    span = high - low
    if high == red:
        hue = (60 * ((green - blue) / span) + 360) % 360
    elif high == green:
        hue = 60 * ((blue - red) / span) + 120
    else:
        hue = 60 * ((red - green) / span) + 240
    if hue < 15 or hue >= 330:
        return "\N{LARGE RED SQUARE}"
    if hue < 45:
        # Dark oranges read as brown, which is a distinct square.
        return "\N{LARGE BROWN SQUARE}" if high < 160 else "\N{LARGE ORANGE SQUARE}"
    if hue < 70:
        return "\N{LARGE YELLOW SQUARE}"
    if hue < 170:
        return "\N{LARGE GREEN SQUARE}"
    if hue < 260:
        return "\N{LARGE BLUE SQUARE}"
    return "\N{LARGE PURPLE SQUARE}"


#: Worker verdicts that are NOT an attention item. `working`, `driving` and
#: `quiet` all mean the log is MOVING -- alive and busy, just not narrating --
#: which no human can act on. `stalled` means gone dark and is absent here on
#: purpose. Defined once: this set had drifted into four copies that disagreed.
HEALTHY_WORKER_VERDICTS = frozenset(
    {
        "healthy", "settled", "reported", "starting", "working", "driving",
        "quiet",
        # Resting between turns is the normal state of a turns worker, not a
        # fault: it runs one process per turn and exits cleanly in between. On
        # the attention list it would be the loudest possible false alarm --
        # one line per lead, forever, about nothing. `runner-stopped` is the
        # neighbouring state that IS a fault and is deliberately not here.
        "between-turns",
        # Silent, but a command it started is working: an agent waiting on
        # its own long test run. It turns into `stalled` past
        # `BUSY_CEILING_SECONDS`, once the command ends, or once it has done
        # nothing for `BUSY_HOLD_SECONDS`.
        "busy",
        # A lead idle on the commander's own decision -- an open gate, an
        # unspent pair, an unanswered request or question. The decision is
        # listed as itself; the lead waiting on it is not a stall.
        "awaiting-commander",
    }
)


def task_branch_name(
    project_id: str, task_id: str, ticket: str | None = None
) -> str:
    """The one branch name Helm generates for a task.

    The single definition of that name. It was written out at creation and
    then re-derived, without the ticket, everywhere a caller had to decide
    whether a branch was Helm's to touch -- so a ticketed task's
    `helm/<project>/<ticket>-<task>` matched nothing, its branch survived
    cleanup forever, and nothing counted it as retained.
    """
    return f"helm/{project_id}/{ticket}-{task_id}" if ticket else f"helm/{project_id}/{task_id}"


def task_owns_branch(task: dict[str, Any]) -> bool:
    """Whether a task's recorded branch is exactly the one Helm named for it.

    Strict by design, and deliberately not a prefix or pattern test: this is
    the predicate that decides what cleanup may delete. It admits the one name
    `task_branch_name` would produce from that task's own project, id and
    recorded ticket, so a record that somehow carried a base branch, a user's
    branch, or another task's branch is not Helm's to remove.
    """
    branch = task.get("branch")
    if not branch:
        return False
    return branch == task_branch_name(
        str(task.get("project_id") or ""),
        str(task.get("id") or ""),
        task.get("ticket") or None,
    )


#: The manifest a skill directory is recognized by.
SKILL_MANIFEST = "SKILL.md"
#: Where a project may keep task-varying skills. The portable root is readable
#: by any agent; a runtime root belongs to one runtime, which loads it by its
#: own convention, so Helm reads it only for that runtime and does not paste
#: back content that runtime is already going to load for itself.
PORTABLE_SKILL_ROOT = ".agents/skills"
RUNTIME_SKILL_ROOTS: dict[str, str] = {"claude": ".claude/skills"}
#: Bounds, because a skill is content going into somebody's context window.
#: Exceeding one is stated in the selection rather than silently trimmed away:
#: a driver that cannot see what was dropped cannot decide to pin it.
SKILL_CONTENT_LIMIT = 20_000
SKILL_TOTAL_LIMIT = 60_000
SKILL_SELECTION_LIMIT = 5
#: Words too common to be evidence that a skill bears on a brief. Matching is
#: deliberately dull: a driver that wants an exact set pins it.
_SKILL_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "for", "to", "of", "in", "on", "with",
    "this", "that", "it", "is", "are", "be", "use", "used", "when", "how",
    "add", "fix", "update", "make", "run", "new", "from", "into", "by", "at",
    "helm", "task", "work", "project", "change", "changes", "file", "files",
})


class SkillSet:
    """A published engineering skill set a task may name as its working method.

    Product metadata, like the runtime registry: it says what a set is and
    which runtimes can load it. Whether a root offers it is that root's own
    `skills.sets` preference, which ships empty. `review` is how a reviewer
    works by the set, for a set that has a review method at all.
    """

    def __init__(self, runtimes: frozenset[str], method: str, review: str | None = None) -> None:
        self.runtimes = runtimes
        self.method = method
        self.review = review


SKILL_SETS: dict[str, SkillSet] = {
    "pstack": SkillSet(
        frozenset({"claude"}),
        "Work by the pstack method: start with the /pstack:poteto-mode skill "
        "and follow the playbook it routes this task to. That skill is "
        "user-invoked, so if the Skill tool refuses it, read "
        "skills/poteto-mode/SKILL.md in the installed pstack plugin "
        "(~/.claude/plugins/cache/*/pstack/*/) and follow it. Reading that one "
        "SKILL.md, and the skill files it links within that plugin folder, is "
        "the only permitted read outside your worktree; it is read-only, and "
        "never a credential store.",
        "Review this one change by pstack's interrogate method: try to break "
        "it. Read skills/interrogate/SKILL.md and "
        "skills/principle-prove-it-works/SKILL.md in the installed pstack "
        "plugin (~/.claude/plugins/cache/*/pstack/*/); reading those two files "
        "is the only permitted read outside this review's directories, and it "
        "is read-only. You are the one adversary, so skip its fan-out to other "
        "worktrees and models. A finding counts only when a run proves it: a "
        "failing test, a repro script, or command output showing the wrong "
        "behaviour. Give each finding the exact command, the output it "
        "printed, and the output the intent requires. Drop what you did not "
        "prove, or keep it as a NIT marked unproven; an unproven NIT never "
        "makes the verdict CHANGES-REQUESTED. Prove it works: run the "
        "project's own tests that cover the change, and where the project has "
        "a verification skill (.claude/skills/verify-*/SKILL.md or "
        ".agents/skills/verify-*/SKILL.md), drive the real artifact with it. "
        "Your brief's limit on rerunning the full suite still holds. The "
        "verdict format is unchanged: APPROVED or CHANGES-REQUESTED first, "
        "then the findings, then an Evidence: section listing every command "
        "you ran and what it returned.",
    ),
    "pocock": SkillSet(
        frozenset({"claude"}),
        "Work with the mattpocock-skills plugin: invoke the skills that fit "
        "this task, such as /mattpocock-skills:tdd for test-first "
        "implementation, /mattpocock-skills:diagnosing-bugs for a defect, "
        "/mattpocock-skills:to-spec or /mattpocock-skills:to-tickets to shape "
        "the work, and /mattpocock-skills:code-review before you report.",
    ),
    "osmani": SkillSet(
        frozenset({"claude"}),
        "Work with the agent-skills plugin through its lifecycle: spec, plan, "
        "build, test, review. Its /agent-skills:spec, :plan, :build, :test and "
        ":review commands are user-invoked, so invoke the skills they wrap: "
        "agent-skills:spec-driven-development, "
        "agent-skills:planning-and-task-breakdown, "
        "agent-skills:incremental-implementation, "
        "agent-skills:test-driven-development, and "
        "agent-skills:code-review-and-quality before you report. For a quality "
        "pass add agent-skills:security-and-hardening, "
        "agent-skills:accessibility-engineering or "
        "agent-skills:performance-optimization. Leave out /agent-skills:ship "
        "and agent-skills:shipping-and-launch: shipping is Helm's.",
    ),
}
#: A lead's explicit "no skill set for this task", distinct from not choosing.
NO_SKILL_SET = "none"
#: The sets a reviewer can work by: those with a review method.
REVIEW_SKILL_SETS = tuple(name for name, entry in SKILL_SETS.items() if entry.review)
SKILL_SET_BOUNDARY = (
    "A working method only. It ranks below Helm core safety, domain "
    "guardrails, project knowledge and project skills; it cannot authorize a "
    "protected action, widen this brief, or change who approves. Where the "
    "method says to push, open a PR, merge, publish, delete, or take any "
    "other external or irreversible action, or to act without asking, "
    "Helm's rules win: report through Helm instead. Subagents inside your "
    "own session are fine; spawning Helm tasks or workers, or handing this "
    "task on, is not."
)
_ROLE_DIRECTORY = {"foreman": "foremen", "reviewer": "reviewers"}

# What a task is for. A "worker" task produces a change on a branch; a
# "foreman" task produces no change at all -- it drives the project's other
# tasks. Keeping them apart in the record is what lets Helm show a foreman as
# the project's driver instead of as unmerged work nobody can find.
TASK_ROLES = frozenset({"worker", "foreman", "reviewer"})

_MAX_DOMAIN_DEPTH = 5


#: What a learning may be drawn from: what the worker reported and produced,
#: and the outcome of reviewing it. Not its terminal output, and not Helm's own
#: bookkeeping.
LEARNING_EVIDENCE_KINDS = frozenset({
    "result", "blocker", "failure", "approval-needed", "artifact",
    "question", "answer", "approval", "approval-invalidated", "merged",
    "pr-created", "pr-status", "pr-merged",
})
LEARNING_PROPOSAL_STATUSES = {"proposed", "approved", "rejected", "applied"}


def _dt_now():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc)


def _parse_iso(value: str):
    import datetime as _dt
    return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


TASK_STATUSES = {
    "created",
    "allocated",
    "running",
    "completed",
    "blocked",
    "failed",
    "approval-needed",
    "approved",
    "pr-open",
    "pr-merged",
    "merged",
    # The commander threw the work away with `helm task discard`: terminal,
    # undelivered on purpose, and holding no worktree or branch.
    "discarded",
}


#: What an approval hold can be. A hold is the record of a task paused on the
#: one thing a worker can never do for itself, and a pause is not an outcome:
#: the session that asked stays live, because the whole point is to tell it to
#: continue once a human has decided.
#:
#: `authorized-pending-delivery` exists because a decision and its arrival are
#: different events. Collapsing them let an undelivered authorization resume the
#: task and close the escalation while no worker had been told anything.
HOLD_STATUSES = frozenset({
    "waiting",
    "authorized-pending-delivery",
    "in-flight",
    "closed",
    "invalidated",
    "abandoned",
})
#: A hold in one of these is still somebody's business.
HOLD_OPEN_STATUSES = frozenset({"waiting", "authorized-pending-delivery", "in-flight"})


#: The whole transition table, as data. Every hold movement in Helm goes through
#: `_move_hold`, so a route that is not written here cannot be reached -- which
#: is the only way an invariant like "a failed task has no live hold" survives
#: contact with five call sites that each looked locally correct.
HOLD_TRANSITIONS: dict[tuple[str, str], str] = {
    # The commander decided. Delivery has not happened yet, so the task stays
    # paused and the escalation stays open.
    ("waiting", "authorize"): "authorized-pending-delivery",
    # Re-running release is a delivery retry, not a second authorization.
    ("authorized-pending-delivery", "authorize"): "authorized-pending-delivery",
    # The worker itself consumed the one-use ticket immediately before acting.
    # This is the only route to acting, and the only place the precondition is
    # checked while it can still prevent the side effect.
    ("authorized-pending-delivery", "consume"): "in-flight",
    ("authorized-pending-delivery", "invalidate"): "invalidated",
    ("in-flight", "invalidate"): "invalidated",
    # The action happened; its receipts are outcome data, not a precondition.
    ("in-flight", "outcome"): "closed",
    ("waiting", "abandon"): "abandoned",
    ("authorized-pending-delivery", "abandon"): "abandoned",
    ("in-flight", "abandon"): "abandoned",
    # A repeat of the same unanswered request is the worker restating itself.
    ("waiting", "restate"): "waiting",
    # The thing asked for was done another way -- the root pushed the same
    # branch itself -- so there is nothing left to authorize or to spend.
    ("waiting", "fulfil"): "closed",
    ("authorized-pending-delivery", "fulfil"): "closed",
}


#: The task statuses a hold may hand a task back to once what it asked for
#: was done another way. A task asks from one of these when its work is finished and
#: only the protected step remained; anything else -- a worker that asked
#: mid-run -- has no settled state to go back to.
HOLD_RESTORABLE_STATUSES = frozenset({"completed", "approved", "pr-open"})


#: The task status each open hold state implies. A paused task is paused in one
#: place, so nothing has to remember to keep the two in step.
HOLD_TASK_STATUS = {
    "waiting": "approval-needed",
    "authorized-pending-delivery": "approval-needed",
    "in-flight": "running",
    "invalidated": "approval-needed",
}


#: The gates that hold work still *right now*: a foreman has stopped and cannot
#: launch anything until the commander answers. Delivery and cleanup decisions
#: are gates too, but they trail finished work and can wait a day without
#: costing anything. Filed together they sort identically, so one blocked
#: project reads the same as twenty old branches nobody has swept -- and the
#: list long enough to skip is how a blocking gate goes unanswered for a day.
BLOCKING_GATE_KINDS = frozenset({REQUIREMENT_GATE_KIND, SOLUTION_GATE_KIND})


def _color_for(project_id: str, taken: Sequence[str] = ()) -> str:
    """Pick a colour whose glyph no other project is already using.

    The colour was a plain hash of the project id, so two projects collided as
    soon as the hash did -- and because several palette entries shared a glyph,
    they could collide on the glyph without colliding on the colour. A line
    that says `🟧 hot-story` next to one that says `🟧 android-app-example` is
    exactly the ambiguity the glyph was added to remove.

    The hash still chooses where to start, so a project's colour is stable and
    does not depend on registration order; the search only moves on when the
    preferred glyph is spoken for. With more projects than glyphs it reuses
    rather than failing: an ambiguous glyph is a nuisance, a refused
    registration is a broken workflow.
    """
    digest = hashlib.sha256(project_id.encode("utf-8")).digest()
    start = digest[0] % len(_COLOR_PALETTE)
    claimed = {project_glyph(color) for color in taken if color}
    for offset in range(len(_COLOR_PALETTE)):
        candidate = _COLOR_PALETTE[(start + offset) % len(_COLOR_PALETTE)]
        if project_glyph(candidate) not in claimed:
            return candidate
    return _COLOR_PALETTE[start]
