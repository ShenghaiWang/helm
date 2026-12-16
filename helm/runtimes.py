"""Built-in agent runtimes for delegated workers.

Helm's native path must not require a provider command, but a worker still has
to be *started* somehow.  This module is the small, auditable table of agent
CLIs Helm knows how to launch, so a task can be delegated to Claude Code,
Codex, or pi without anyone writing an ``agents.json`` first.

Nothing here is authority.  A runtime contributes exactly three things: the
executable and argv shape that hands an agent one prompt, the narrow set of
credential variables that runtime reads (worker environments are scrubbed, so
an unlisted variable stays stripped), and an environment marker used to guess
which runtime *this* Helm session is itself running under.  Availability is
still proved by finding the executable, a configured profile always outranks a
built-in default, and a wrong guess is corrected by naming a runtime
explicitly rather than by editing this file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Sequence

# A launch command may carry this token once; Helm replaces it with the
# assignment's bootstrap prompt after the worker's context document exists.
PROMPT_PLACEHOLDER = "{prompt}"

# An assignment's context document lives in Helm state, deliberately outside
# the project worktree so it can never be committed into the project. A runtime
# that gates file access per directory therefore has to be told about it, or it
# stalls before it can read its own brief.
WORKER_DIR_PLACEHOLDER = "{worker_dir}"

# Helm's state directory. A worker reports by running a Helm command, and that
# command writes to the store -- so a runtime that sandboxes writes to the
# worktree cannot report at all, and goes silent while looking like it is
# working. Runtimes that gate writes per directory are told about this one.
STATE_DIR_PLACEHOLDER = "{state_dir}"
# The project repository's shared Git directory. A task worktree's `.git` is a
# file pointing into it, so every commit writes there, outside the worktree.
GIT_COMMON_DIR_PLACEHOLDER = "{git_common_dir}"
# A per-worker settings file for runtimes that take one; empty when the
# launch wrote none, and the flag in front of it goes with it.
WORKER_SETTINGS_PLACEHOLDER = "{worker_settings}"
# The state and Git directories as one TOML array, embedded inside a config
# override (`key=<array>`) for a runtime that takes extra writable roots only
# that way. An empty directory is left out of the array, never written as "".
WRITABLE_ROOTS_TOML_PLACEHOLDER = "{writable_roots_toml}"

#: Slot for the agent session a turn resumes. Turn-based execution runs a
#: worker as a series of non-interactive invocations that share one
#: session, so the argv that starts the first turn and the argv that
#: resumes a later one are recorded per runtime, like everything else here.
SESSION_PLACEHOLDER = "{session}"

#: How a runtime's session id becomes known: `preset` means Helm chooses it
#: and passes it on the first turn (Claude Code takes --session-id), `reported`
#: means the runtime prints it during the first turn and Helm reads it back.
SESSION_PRESET = "preset"
SESSION_REPORTED = "reported"


#: How a runtime accepts an effort level. Not every one does, and the three
#: that do disagree on the mechanism, so Helm names the mechanism rather than
#: assuming every CLI grew the same flag.
EFFORT_UNSUPPORTED = "unsupported"
EFFORT_FLAG = "flag"
EFFORT_CONFIG = "config"
#: The runtime has no effort setting, but expresses "think harder" by running
#: a different model. pi is the shipped example. The level -> model map is
#: taught per root rather than shipped, because model names change constantly
#: and a stale map is worse than none.
EFFORT_MODEL = "model"


@dataclass(frozen=True)
class AgentRuntime:
    """One agent CLI Helm knows how to start as a worker."""

    id: str
    name: str
    # Interactive argv, used when the worker gets a real terminal (a Herdr
    # pane), so the agent renders its session and the user can type into it.
    interactive: tuple[str, ...]
    # Non-interactive argv, used by the process fallback where stdout is a
    # pipe and a full-screen TUI would only produce escape noise.
    noninteractive: tuple[str, ...]
    # Environment variables this runtime reads for credentials or config.
    # Forwarded only for a worker actually launched with this runtime.
    env_passthrough: tuple[str, ...]
    # Variables the CLI sets in its own children; presence means this Helm
    # session is probably running inside that agent.  Best effort only.
    detect_env: tuple[str, ...]
    # Flag that selects a model. Needed when only one runtime is installed and
    # a review still has to be run by something other than the author.
    model_flag: str = "--model"
    #: How this runtime accepts a reasoning-effort level, if at all. Effort is
    #: not a property runtimes share: Claude Code takes a session flag, Codex
    #: takes a config override, pi expresses "think harder" by swapping in a
    #: different model, and opencode carries it inside the model id. Helm
    #: records the mechanism rather than assuming a flag, because a silently
    #: dropped effort is a cost and a quality difference nobody can see
    #: afterwards.
    effort_mechanism: str = EFFORT_UNSUPPORTED
    #: The argument that carries it, read according to `effort_mechanism`: a
    #: flag name for `flag`, a config key for `config`.
    effort_argument: str = ""
    #: For EFFORT_MODEL: level -> model id. Empty when nothing was taught.
    effort_models: Mapping[str, str] = field(default_factory=dict)
    #: The levels this runtime accepts, lowest first. Empty means unknown, and
    #: Helm then refuses rather than passing a level the CLI may reject.
    effort_levels: tuple[str, ...] = ()
    #: The in-session command that changes effort on a running agent, for the
    #: runtimes that have one. Helm can send it into a live pane; a launch
    #: flag cannot help a session that is already going.
    effort_command: str = ""
    #: Turn-based execution: argv for the first turn and for a resumed one,
    #: both non-interactive with structured output. Empty means this runtime
    #: has no way to resume a session, so a later turn starts fresh with a
    #: catch-up brief instead.
    turn_start: tuple[str, ...] = ()
    turn_resume: tuple[str, ...] = ()
    session_style: str = SESSION_REPORTED
    #: The name `herdr integration status` lists this runtime under, when it
    #: is not the runtime's own id. Herdr names integrations after its own
    #: agent kinds, and one of them (`antigravity-cli`) is not the id a task
    #: names, so the mapping is recorded rather than guessed from spelling.
    herdr_integration: str = ""

    def supports_turns(self) -> bool:
        return bool(self.turn_start)

    def herdr_integration_name(self) -> str:
        """The key this runtime carries in Herdr's integration inventory."""
        return self.herdr_integration or self.id

    def with_model(self, model: str | None, *, interactive: bool) -> list[str]:
        command = self.command(interactive=interactive)
        if not model:
            return command
        # Insert before the prompt so a variadic option cannot swallow it.
        return [command[0], self.model_flag, model, *command[1:]]

    def accepts_effort(self, level: str) -> bool:
        """Whether this runtime can express `level` at launch."""
        if self.effort_mechanism == EFFORT_UNSUPPORTED:
            return False
        if self.effort_mechanism == EFFORT_MODEL:
            return level in self.effort_models
        return bool(self.effort_levels) and level in self.effort_levels

    def effort_model(self, level: str | None) -> str | None:
        """The model that realises `level`, for a model-swap runtime."""
        if not level or self.effort_mechanism != EFFORT_MODEL:
            return None
        return self.effort_models.get(level)

    def with_effort(self, command: Sequence[str], effort: str | None) -> list[str]:
        """Add the effort selection to an already-built command.

        Silently returns the command unchanged only when there is nothing to
        add. A level this runtime cannot express is the caller's error to
        refuse -- see `Coordinator._require_effort_supported` -- because
        dropping it here would spend the commander's money at a level they did
        not choose and leave no trace of the difference.
        """
        actual = list(command)
        if not effort or self.effort_mechanism == EFFORT_UNSUPPORTED:
            return actual
        if self.effort_argument in actual:
            return actual
        if self.effort_mechanism == EFFORT_FLAG:
            return [actual[0], self.effort_argument, effort, *actual[1:]]
        if self.effort_mechanism == EFFORT_CONFIG:
            # A config override, not a flag: the key and value travel together
            # as one argument to the runtime's own -c option.
            return [actual[0], "-c", f"{self.effort_argument}={effort}", *actual[1:]]
        return actual

    def command(self, *, interactive: bool) -> list[str]:
        return list(self.interactive if interactive else self.noninteractive)

    def environment(self, source: Mapping[str, str] | None = None) -> dict[str, str]:
        source = os.environ if source is None else source
        return {name: source[name] for name in self.env_passthrough if source.get(name)}


BUILTIN_RUNTIMES: tuple[AgentRuntime, ...] = (
    AgentRuntime(
        id="claude",
        name="Claude Code",
        # Claude Code publishes a session flag and an in-session command.
        effort_mechanism=EFFORT_FLAG,
        effort_argument="--effort",
        effort_levels=("low", "medium", "high", "xhigh", "max"),
        effort_command="/effort",
        # A Helm worker runs in a pane nobody is watching, so an interactive
        # permission prompt is not a safety gate -- it is a deadlock. The
        # boundary that actually holds is the one Helm enforces: an isolated
        # worktree, a scrubbed environment, and the core safety rules the
        # assignment opens with. --add-dir grants the worker its own context
        # document, which lives outside the worktree by design.
        # Ordering is load-bearing: --add-dir takes a VARIADIC list, so it
        # swallows whatever follows it. The prompt must never sit directly
        # after it -- another flag has to terminate the list first, or the
        # agent starts with an empty prompt and waits forever.
        # --settings carries the one hook Helm needs in a worker: a
        # SessionStart line telling the session to arm a watch on its inbox,
        # the same way this repository's own hook arms the root's watch. It
        # merges with the project's own .claude settings rather than
        # replacing them, and it is written per worker so nothing lands in
        # the project checkout.
        interactive=(
            "claude",
            "--add-dir",
            WORKER_DIR_PLACEHOLDER,
            "--settings",
            WORKER_SETTINGS_PLACEHOLDER,
            "--permission-mode",
            "bypassPermissions",
            PROMPT_PLACEHOLDER,
        ),
        noninteractive=(
            "claude",
            "--add-dir",
            WORKER_DIR_PLACEHOLDER,
            "--settings",
            WORKER_SETTINGS_PLACEHOLDER,
            "--permission-mode",
            "bypassPermissions",
            "--print",
            PROMPT_PLACEHOLDER,
        ),
        env_passthrough=(
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_MODEL",
            "CLAUDE_CONFIG_DIR",
        ),
        detect_env=("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"),
        # Turns: one --print invocation per turn, streaming JSON so the pane
        # shows progress and Helm reads the final result; Helm chooses the
        # session id up front and resumes it on every later turn.
        turn_start=(
            "claude",
            "--add-dir",
            WORKER_DIR_PLACEHOLDER,
            "--settings",
            WORKER_SETTINGS_PLACEHOLDER,
            "--permission-mode",
            "bypassPermissions",
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--session-id",
            SESSION_PLACEHOLDER,
            PROMPT_PLACEHOLDER,
        ),
        turn_resume=(
            "claude",
            "--add-dir",
            WORKER_DIR_PLACEHOLDER,
            "--settings",
            WORKER_SETTINGS_PLACEHOLDER,
            "--permission-mode",
            "bypassPermissions",
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--resume",
            SESSION_PLACEHOLDER,
            PROMPT_PLACEHOLDER,
        ),
        session_style=SESSION_PRESET,
    ),
    AgentRuntime(
        id="codex",
        name="Codex CLI",
        # No flag; reasoning effort is a config override, and the vocabulary
        # is OpenAI's rather than Claude Code's.
        effort_mechanism=EFFORT_CONFIG,
        effort_argument="model_reasoning_effort",
        effort_levels=("minimal", "low", "medium", "high"),
        # Same reason as Claude Code's permission mode: a Helm worker runs in
        # a pane nobody is watching, so an approval prompt is a deadlock, not a
        # gate.
        # --add-dir names the one directory reporting needs. Codex otherwise
        # confines writes to the workspace, which excludes Helm's state -- so
        # `helm worker message` fails with "Operation not permitted" and the
        # worker goes silent while looking like it is working. That cost a
        # completed, correct review: the verdict existed only in the
        # reviewer's pane and reached nobody.
        # --sandbox is required for that to take effect, and omitting it does
        # not keep the sandbox narrow -- it makes Codex refuse the flag
        # outright: "Ignoring --add-dir because the effective permissions do
        # not allow additional writable roots", then exit 1. So every codex
        # worker died at launch, which took the independent reviewer with it
        # and silently reduced code review to same-runtime self-review.
        # workspace-write is the narrower of the two modes Codex offers here;
        # danger-full-access would drop the sandbox entirely. This grants the
        # workspace plus exactly the named directories, which is the boundary
        # that was always intended.
        # The second --add-dir is the project's shared Git directory. A task
        # worktree's `.git` is a file pointing at `<repo>/.git/worktrees/<id>`,
        # and a commit writes the index there and objects and refs into the
        # common dir -- both outside the worktree the sandbox allows. Without
        # it a codex author edits freely, then cannot commit: "sandbox denies
        # shared Git index write", and the round ends as a blocker with the
        # finished work sitting uncommitted.
        interactive=(
            "codex",
            "--sandbox",
            "workspace-write",
            "--add-dir",
            STATE_DIR_PLACEHOLDER,
            "--add-dir",
            GIT_COMMON_DIR_PLACEHOLDER,
            "--ask-for-approval",
            "never",
            PROMPT_PLACEHOLDER,
        ),
        noninteractive=(
            "codex",
            "exec",
            "--sandbox",
            "workspace-write",
            "--add-dir",
            STATE_DIR_PLACEHOLDER,
            "--add-dir",
            GIT_COMMON_DIR_PLACEHOLDER,
            PROMPT_PLACEHOLDER,
        ),
        env_passthrough=(
            "OPENAI_API_KEY",
            "CODEX_API_KEY",
            "CODEX_HOME",
        ),
        detect_env=("CODEX_SANDBOX",),
        # Turns: `codex exec --json` prints the thread id in its first events
        # and `codex exec resume <id>` continues it.
        turn_start=(
            "codex",
            "exec",
            "--json",
            "--sandbox",
            "workspace-write",
            "--add-dir",
            STATE_DIR_PLACEHOLDER,
            "--add-dir",
            GIT_COMMON_DIR_PLACEHOLDER,
            PROMPT_PLACEHOLDER,
        ),
        # `codex exec resume` takes neither --sandbox nor --add-dir: it exits
        # 2 with "unexpected argument '--sandbox'", which stranded every codex
        # worker that needed a second turn. It does take -c, so the same
        # boundary travels as config overrides: workspace-write plus exactly
        # the state and Git directories as extra writable roots.
        turn_resume=(
            "codex",
            "exec",
            "resume",
            "--json",
            "-c",
            'sandbox_mode="workspace-write"',
            "-c",
            "sandbox_workspace_write.writable_roots=" + WRITABLE_ROOTS_TOML_PLACEHOLDER,
            SESSION_PLACEHOLDER,
            PROMPT_PLACEHOLDER,
        ),
    ),
    AgentRuntime(
        id="pi",
        name="pi",
        # Helm-created worker worktrees contain project-local files that Pi
        # otherwise asks the user to trust. No user is present to answer that
        # bootstrap prompt in either worker launch mode.
        interactive=("pi", "--approve", PROMPT_PLACEHOLDER),
        noninteractive=("pi", "--approve", "--print", PROMPT_PLACEHOLDER),
        env_passthrough=(
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "GOOGLE_GENERATIVE_AI_API_KEY",
        ),
        detect_env=("PI_CODING_AGENT",),
    ),
    AgentRuntime(
        id="opencode",
        name="opencode",
        # Same reason as every runtime above: a Helm worker runs in a pane
        # nobody is watching, so a permission prompt is a deadlock, not a gate.
        # `--auto` is opencode's form of that.
        #
        # There is deliberately no --add-dir analogue here, and that absence
        # was *checked* rather than assumed -- assuming it is what silently
        # killed every codex worker until the flags above were found. Under
        # `--auto` opencode writes to absolute paths outside its working
        # directory, so a worker can reach Helm's state and `helm worker
        # message` lands. A runtime that could not do that would go silent
        # while looking like it was working.
        #
        # Interactive is the TUI seeded with --prompt; non-interactive is the
        # `run` subcommand. `--model` is accepted both before the subcommand
        # and after it, which is what `with_model` needs, since it inserts the
        # flag directly after argv[0].
        interactive=("opencode", "--auto", "--prompt", PROMPT_PLACEHOLDER),
        noninteractive=("opencode", "run", "--auto", PROMPT_PLACEHOLDER),
        # opencode keeps credentials in ~/.local/share/opencode/auth.json and
        # config in ~/.config/opencode, both reached through HOME, which
        # survives the worker scrub. These are forwarded for roots that
        # configure a provider by environment instead.
        env_passthrough=(
            "OPENROUTER_API_KEY",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "GOOGLE_GENERATIVE_AI_API_KEY",
        ),
        detect_env=("OPENCODE", "OPENCODE_PID"),
    ),
    AgentRuntime(
        id="cursor",
        name="Cursor CLI",
        # Same reason as every runtime above: nobody is watching this pane, so
        # an approval prompt is a deadlock rather than a gate. `--force` is
        # cursor's form of that (`--yolo` is documented as its alias).
        #
        # The executable is `cursor-agent`, not `cursor`. Herdr recognises this
        # agent, which is why it appeared under "integrations not in Helm's
        # built-ins" -- but Herdr recognising a running agent is not a launch
        # recipe, so it was unusable for Helm work until this entry existed.
        #
        # It publishes BOTH `--add-dir` and `--sandbox`, the pair that usually
        # means writes are confined and Helm's state would be out of reach --
        # the failure that silenced every codex worker. It is not confined:
        # under `--force` it writes to an absolute path outside its working
        # directory, checked by running it rather than inferred from the flags
        # existing. So `helm worker message` lands and no extra grant is needed.
        #
        # Interactive takes the prompt positionally; `--print` is the
        # non-interactive form and is documented as retaining every tool,
        # including write and shell. `--model` sits before the prompt, which is
        # what `with_model` needs.
        interactive=("cursor-agent", "--force", PROMPT_PLACEHOLDER),
        noninteractive=("cursor-agent", "--force", "--print", PROMPT_PLACEHOLDER),
        turn_start=(
            "cursor-agent", "--force", "--print", "--output-format", "stream-json", PROMPT_PLACEHOLDER,
        ),
        turn_resume=(
            "cursor-agent", "--force", "--print", "--output-format", "stream-json",
            "--resume", SESSION_PLACEHOLDER, PROMPT_PLACEHOLDER,
        ),
        # Auth is a login under HOME, which survives the worker scrub.
        # CURSOR_API_KEY is forwarded for roots that authenticate by
        # environment instead; CURSOR_API_ENDPOINT for a proxied install.
        env_passthrough=(
            "CURSOR_API_KEY",
            "CURSOR_API_ENDPOINT",
        ),
        detect_env=("CURSOR_AGENT", "CURSOR_TRACE_ID"),
    ),
    AgentRuntime(
        id="omp",
        name="Oh My Pi",
        # Same reason as every runtime above: nobody is watching this pane, so
        # an approval prompt is a deadlock rather than a gate.
        #
        # omp publishes `--add-dir`, which usually means writes are confined
        # and Helm's state would be out of reach -- the failure that silenced
        # every codex worker. It is not: under `--auto-approve` omp writes to
        # absolute paths outside its working directory, verified before this
        # entry was written rather than inferred from the flag's existence. So
        # `helm worker message` lands and no extra grant is needed.
        interactive=("omp", "--auto-approve", PROMPT_PLACEHOLDER),
        noninteractive=("omp", "--auto-approve", "--print", PROMPT_PLACEHOLDER),
        # Auth lives in an omp profile under HOME, which survives the worker
        # scrub. These are forwarded for roots that configure a provider by
        # environment instead. PI_SMOL_MODEL and friends are deliberately not
        # here: they choose models, and model choice belongs to the task.
        env_passthrough=(
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "GOOGLE_GENERATIVE_AI_API_KEY",
        ),
        detect_env=("OMPCODE",),
    ),
    AgentRuntime(
        id="devin",
        name="Devin CLI",
        # Same reason as every runtime above: nobody is watching this pane, so
        # an approval prompt is a deadlock rather than a gate. Devin's
        # permission modes were probed one by one in print mode: `auto`
        # approves reads only, `accept-edits` and `smart` both rejected a write
        # to an absolute path outside the working directory with "rejected a
        # tool call that requires confirmation ... Use --permission-mode
        # dangerous", so only `dangerous` lets `helm worker message` land in
        # Helm's state. That is the same bar `--force` and `--auto` clear for
        # cursor and opencode.
        #
        # A fresh worktree is an untrusted workspace to Devin and print mode
        # refuses it outright ("Refusing to run in an untrusted workspace"),
        # so trust enforcement is switched off per launch; every Helm worktree
        # is one Helm made.
        #
        # Interactive takes the prompt after `--` (a bare positional opens
        # Devin Desktop instead); `-p` is the non-interactive form and takes
        # the prompt as its own value. `--model` is a global option, which is
        # what `with_model` needs since it inserts directly after argv[0].
        interactive=(
            "devin", "--respect-workspace-trust", "false",
            "--permission-mode", "dangerous", "--", PROMPT_PLACEHOLDER,
        ),
        noninteractive=(
            "devin", "--respect-workspace-trust", "false",
            "--permission-mode", "dangerous", "-p", PROMPT_PLACEHOLDER,
        ),
        # Auth is a login stored under HOME (`devin auth status` says where),
        # which survives the worker scrub; nothing is forwarded by name.
        env_passthrough=(),
        detect_env=(),
        # Like opencode, effort lives inside the model id (`swe-2-low`,
        # `gpt-6-astra-high`, ...): no flag of its own, so a stated level is
        # refused until a root teaches the level -> model map with
        # `effort.runtimes.devin = model::high=<id>,low=<id>`, exactly as pi.
    ),
    AgentRuntime(
        id="antigravity",
        name="Antigravity CLI",
        # Herdr lists this agent as `antigravity-cli`, not by the id a task
        # names, so the integration key is recorded here.
        herdr_integration="antigravity-cli",
        # The executable is `agy`. Every choice below is provenance, not a
        # permanent fact: it was probed against agy 1.5.x in a throwaway
        # directory, writing to an absolute path outside the working directory
        # -- the way `helm worker message` reaches Helm's state -- with a shell
        # command, not a file-edit tool, because reporting, tests and commits
        # are all shell commands. Re-probe on upgrade.
        #
        # Permissions, mode by mode. In that probe `--mode accept-edits`
        # refused in print mode: "a tool required the 'command' permission
        # that headless mode cannot prompt for, so it was auto-denied", so it
        # could not run a test or a commit at all. `--mode auto` was
        # unavailable on the probing account in print mode ("continuing in
        # the default mode"), and availability is per account, so it cannot be
        # relied on for the non-interactive or turn
        # forms; interactively it did land the write, but Auto mode approves
        # by classifier ("edits & safe commands auto-approved") and its own
        # changelog says it still asks for some writes outside the workspace,
        # and a question in a pane nobody watches is a deadlock. So it is
        # `--dangerously-skip-permissions`, the same bar `dangerous`,
        # `--force` and `--auto` clear for devin, cursor and opencode: under
        # it the outside write landed in print, stream-json and interactive
        # form alike.
        #
        # Interactive mode also asks "Do you trust the contents of this
        # project?" in every fresh directory, and neither permission flag
        # skips it. Trust is not inherited from a parent folder (probed), but
        # `--settings` takes a session-only settings file that is never saved,
        # and a `trustedWorkspaces` entry naming the exact worktree there
        # removes the dialog -- so Helm writes that file per worker (see
        # `_worker_settings_file`) and the commander's own settings are never
        # touched.
        #
        # `-i` and `-p` each take the prompt as their own value (`-p --mode
        # x` fails with "-p took '--mode' as its prompt"), so both sit last.
        # `--model` and `--effort` were both confirmed accepted ahead of them,
        # which is where `with_model` and `with_effort` put them.
        interactive=(
            "agy", "--settings", WORKER_SETTINGS_PLACEHOLDER,
            "--dangerously-skip-permissions", "-i", PROMPT_PLACEHOLDER,
        ),
        noninteractive=(
            "agy", "--settings", WORKER_SETTINGS_PLACEHOLDER,
            "--dangerously-skip-permissions", "-p", PROMPT_PLACEHOLDER,
        ),
        # Turns: `--output-format stream-json` prints `conversation_id` in its
        # first `init` event, and `--conversation <id>` resumed that same
        # conversation (it recalled a codeword from the first turn). See
        # `parse_turn_output` for the event shape.
        turn_start=(
            "agy", "--settings", WORKER_SETTINGS_PLACEHOLDER,
            "--dangerously-skip-permissions", "--output-format", "stream-json",
            "-p", PROMPT_PLACEHOLDER,
        ),
        turn_resume=(
            "agy", "--settings", WORKER_SETTINGS_PLACEHOLDER,
            "--dangerously-skip-permissions", "--output-format", "stream-json",
            "--conversation", SESSION_PLACEHOLDER, "-p", PROMPT_PLACEHOLDER,
        ),
        session_style=SESSION_REPORTED,
        # A session flag with Claude Code's vocabulary. Whether a level is on
        # offer depends on the model, and in the probe agy said so loudly
        # rather than dropping it: one model "has no 'max' effort", and a
        # model id that already names a level "conflicts with --effort=high".
        # Both refused the launch outright. Which models offer which levels
        # changes with the catalogue, so none is recorded here.
        effort_mechanism=EFFORT_FLAG,
        effort_argument="--effort",
        effort_levels=("low", "medium", "high", "xhigh", "max"),
        # Auth is a sign-in under HOME, which survives the worker scrub; there
        # is no status subcommand to ask. These are forwarded for roots that
        # authenticate by environment instead: a Gemini API key, or
        # Application Default Credentials (`AGY_ADC_AUTH`, as agy's own
        # changelog documents it, plus the standard variable that locates ADC).
        env_passthrough=(
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "AGY_ADC_AUTH",
            "GOOGLE_APPLICATION_CREDENTIALS",
        ),
        # Both seen in the environment agy gives its own shell commands
        # (names only were read). `AI_AGENT` is set too, but it is generic.
        detect_env=("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID"),
    ),
)

_BY_ID = {runtime.id: runtime for runtime in BUILTIN_RUNTIMES}

# ---------- naming an agent and a model ----------
#
# Both of these end up in an argv, so the only question either one answers is
# "can this turn into shell, or into another argument". Neither validates that
# the thing named exists: that is the runtime's answer to give, and a list of
# valid models baked in here would go stale the first week. They live in this
# module because it is the one place that owns the vocabulary of agents and
# models, and because the preferences layer needs them without importing core.

_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:~/-]{0,127}")


def validate_agent_id(agent_id: object) -> str:
    """Accept a runtime/profile id without letting it become a command."""
    if not isinstance(agent_id, str) or not _AGENT_ID.fullmatch(agent_id):
        raise ValueError(
            "agent id must be 1-64 characters: letters, numbers, '.', '_' or '-' only"
        )
    return agent_id


def validate_model_id(model_id: object) -> str:
    """Accept a model name without letting it become a command.

    Deliberately wider than an agent id: real model names carry slashes and
    colons -- ``openrouter/~vendor/model-latest``, ``model:high`` -- so the
    check is that it cannot turn into shell or another argument, not that it
    matches any one vendor's spelling.
    """
    if not isinstance(model_id, str) or not _MODEL_ID.fullmatch(model_id):
        raise ValueError(
            "model must be 1-128 characters: letters, numbers, '.', '_', ':', "
            "'~', '/' or '-' only"
        )
    return model_id


# ---------- model families: generic technical metadata ----------
#
# Which vendor's family a model identifier belongs to is a *fact* about the
# identifier, not a policy about what may run it. Helm ships the classifier
# because gateway spellings make the question genuinely hard, and because a
# root that wants to restrict a family needs something reliable to name.
#
# Nothing here refuses anything. A family becomes a restriction only when a
# root's own ``preferences.json`` says so -- see ``helm/preferences.py``. That
# separation is the point: shipped Helm imposes no operator's runtime choice on
# anybody who clones it.

# Segments are split on the separators gateways and provider-qualified ids use:
# ``anthropic/claude-opus-4``, ``openrouter/anthropic/claude-3.5-sonnet``,
# ``vertex:claude-sonnet-4``, ``bedrock/us.anthropic.claude-sonnet-4-v1:0``.
_MODEL_SEGMENTS = re.compile(r"[/:@|,]+")

# The provider whose whole catalogue is Claude. A path segment naming it is
# enough on its own, which is what catches gateway spellings whose model half
# is abbreviated past recognition.
_ANTHROPIC_SEGMENT = "anthropic"

# ``claude`` anywhere at the head of a segment, plus the bare family aliases
# agent CLIs accept in place of a full id. The aliases are deliberately narrow:
# they match alone or with a version-shaped suffix, so ``opus-4.1`` and
# ``sonnet-4-5`` are Claude while ``opus-magnum`` and ``sonnetize`` are not.
_CLAUDE_NAME = re.compile(r"^claude(?:[-._].*)?$")
_CLAUDE_ALIAS = re.compile(r"^(?:opus|sonnet|haiku|fable)(?:[-._]?\d[a-z0-9._-]*)?$")

# Some gateways flatten the provider into the model half of one segment rather
# than keeping it as its own path element: ``azure/anthropic-claude-sonnet-4``
# has no ``anthropic`` segment at all. So a segment's own ``-``/``.``/``_``
# tokens are checked too. Token equality, never a substring: ``myanthropic``
# and ``claudette`` are single tokens that match nothing.
_PROVIDER_TOKENS = re.compile(r"[-._]+")
_CLAUDE_TOKENS = frozenset({_ANTHROPIC_SEGMENT, "claude"})


def is_claude_model(model: str | None) -> bool:
    """Report whether a model identifier names a Claude-family model.

    Narrow on purpose. Matching a bare substring would classify any string
    that happens to contain ``haiku`` as Claude and refuse a launch nobody
    asked to restrict, so every test here is anchored to a whole segment of
    the identifier.
    """
    if not model:
        return False
    for segment in _MODEL_SEGMENTS.split(model.strip().lower()):
        if not segment:
            continue
        if _CLAUDE_NAME.match(segment) or _CLAUDE_ALIAS.match(segment):
            return True
        # Bedrock-style ids carry the family inside one dotted segment, and
        # provider-prefixed gateway ids carry it inside a dashed one.
        if _CLAUDE_TOKENS & set(_PROVIDER_TOKENS.split(segment)):
            return True
    return False


# ``gemini`` at the head of a segment (``gemini-3.8-flash-low``,
# ``google/gemini-4-hydrogen``, ``vertex_ai:gemini-...``), or as a whole token
# inside one (``google-gemini-...``). Token equality again, so ``geminiish``
# matches nothing. Google's other families -- Gemma, say -- are not Gemini,
# which is why a bare ``google`` segment is deliberately not enough.
_GEMINI_NAME = re.compile(r"^gemini(?:[-._].*)?$")


def is_gemini_model(model: str | None) -> bool:
    """Report whether a model identifier names a Gemini-family model."""
    if not model:
        return False
    for segment in _MODEL_SEGMENTS.split(model.strip().lower()):
        if not segment:
            continue
        if _GEMINI_NAME.match(segment) or "gemini" in _PROVIDER_TOKENS.split(segment):
            return True
    return False


# family id -> classifier. The shape is the contract, so another vendor family
# is a function and a line here rather than a new boundary threaded through
# core. A root names these ids in `model.runtimes.<family>`.
MODEL_FAMILIES: dict[str, "Callable[[str | None], bool]"] = {
    "claude": is_claude_model,
    "gemini": is_gemini_model,
}


def model_family_ids() -> list[str]:
    return sorted(MODEL_FAMILIES)


def model_families(model: str | None) -> tuple[str, ...]:
    """Every family a model identifier belongs to, in stable order."""
    if not model:
        return ()
    return tuple(family for family in model_family_ids() if MODEL_FAMILIES[family](model))


# Flags that select a model in the CLIs Helm knows how to launch. Every
# built-in runtime publishes ``--model``; none of them establishes a short
# form here, so none is guessed -- an invented ``-m`` would refuse launches for
# a flag that may mean something else entirely to the command being run.
_MODEL_FLAGS = frozenset({runtime.model_flag for runtime in BUILTIN_RUNTIMES})


def replace_model(command: Sequence[str], model: str) -> list[str]:
    """Put `model` into a command, replacing any model already named.

    Used where effort is realised as a model swap: the command may already
    carry the runtime's default choice, and appending a second flag is how a
    runtime ends up parsing a list instead of a name.
    """
    actual = list(command)
    for index, token in enumerate(actual):
        if token in _MODEL_FLAGS and index + 1 < len(actual):
            actual[index + 1] = model
            return actual
    if not actual:
        return actual
    return [actual[0], "--model", model, *actual[1:]]


def model_in_command(command: Sequence[str]) -> str | None:
    """Find the model a command selects for itself, if it is visible.

    A model does not have to arrive through Helm's model field: a configured
    profile or a caller-supplied command can bake ``--model`` straight into
    argv, which would otherwise walk past a boundary checked only where Helm
    places a model itself.

    **This reads argv and nothing else, which is the exact limit of it.** A
    command that is an opaque wrapper -- a shell script, an alias, a launcher
    that reads its own config file or an environment variable, or one that
    spells the selection in a form not listed here -- can still choose a model
    Helm never sees, and Helm does not pretend otherwise: it cannot execute or
    introspect the wrapper to find out. Naming a runtime with its own command
    is a deliberate act by whoever configured this root, and the pairing there
    is theirs to keep. What is *visible* is refused.
    """
    parts = list(command)
    for index, part in enumerate(parts):
        flag, joined, inline = part.partition("=")
        if flag not in _MODEL_FLAGS:
            continue
        if joined:
            # `--model=` states an empty value. The next argument is the
            # prompt, not the model, and reading it as one would refuse a
            # launch over whatever the brief happened to mention.
            value = inline
        else:
            value = parts[index + 1] if index + 1 < len(parts) else ""
        if value:
            return value
    return None


def family_pairing_error(
    model: str,
    family: str,
    allowed: Iterable[str],
    runtime_id: str | None,
    reason: str = "",
) -> str:
    """The one message every rejected model-family/runtime pairing uses.

    It names the preference that produced the refusal, because the refusal is
    a *local* choice: somebody reading it on another machine, or six months
    later, has to be able to tell that Helm did not decide this and to find the
    one command that changes it.
    """
    named = runtime_id or "an unnamed runtime"
    permitted = ", ".join(sorted(allowed))
    first = sorted(allowed)[0]
    return (
        f"model {model} is in the {family} model family, which this Helm root's "
        f"preferences restrict to the {permitted} runtime(s), but {named} was "
        "selected"
        + (f" because {reason}" if reason else "")
        + f". Name --agent {first}, or choose a model outside the {family} family "
        f"for {named}. Helm will not substitute a runtime or a model for you. "
        f"This restriction is local to this root: remove it with "
        f"`helm prefs unset model.runtimes.{family}`."
    )


# A bare family alias carrying a version, with no ``claude-`` prefix and no
# provider segment: ``sonnet-5-5``, ``opus-4.1``. The family classifier above
# rightly reads these as Claude, but Claude Code itself accepts only the bare
# alias (``sonnet``) or the full id (``claude-sonnet-5-5``). Launched with the
# versioned alias, the session stops at "There's an issue with the selected
# model" inside an unwatched pane, and the task stalls until someone looks: a
# reviewer sat there for fifteen minutes before the watchdog's stall notice.
_CLAUDE_CODE_VERSIONED_ALIAS = re.compile(
    r"^(opus|sonnet|haiku|fable)[-._](\d[a-z0-9._-]*)$"
)


def claude_code_model_problem(model: str) -> str | None:
    """Return why Claude Code cannot start with ``model``, or None if it can.

    Only the one shape known to fail is refused, so a new model id, a gateway
    spelling or a bare alias is never second-guessed.
    """
    match = _CLAUDE_CODE_VERSIONED_ALIAS.fullmatch(model.strip().lower())
    if not match:
        return None
    family, version = match.groups()
    return (
        f"Claude Code does not accept the model name {model!r}: it takes a bare "
        f"alias ({family!r}) or a full id (e.g. 'claude-{family}-{version}'). "
        "Helm refuses it here rather than starting a session that stops at a "
        "model error in an unwatched pane."
    )


# runtime id -> a check of the model spellings that runtime itself accepts.
# Separate from the family classifier: that one says which vendor a name
# belongs to, this one says whether a given CLI will actually start with it.
_RUNTIME_MODEL_CHECKS: dict[str, "Callable[[str], str | None]"] = {
    "claude": claude_code_model_problem,
}


def runtime_model_problem(runtime_id: str | None, model: str | None) -> str | None:
    """Why ``runtime_id`` cannot start with ``model``, or None when it can (or is unknown)."""
    if not runtime_id or not model:
        return None
    check = _RUNTIME_MODEL_CHECKS.get(runtime_id)
    return check(model) if check else None


def builtin_runtime(runtime_id: str | None) -> AgentRuntime | None:
    if not runtime_id:
        return None
    return _BY_ID.get(runtime_id)


def builtin_runtime_ids() -> list[str]:
    return [runtime.id for runtime in BUILTIN_RUNTIMES]


def parse_herdr_integration_status(output: str) -> dict[str, str]:
    """Parse ``herdr integration status`` without retaining local paths."""
    statuses: dict[str, str] = {}
    for raw in output.splitlines():
        line = raw.strip()
        match = re.match(r"^([A-Za-z0-9_-]+):\s+([^()]+?)(?:\s+\(|$)", line)
        if match:
            statuses[match.group(1)] = match.group(2).strip()
    return statuses


def herdr_integration_status(source: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """Return Herdr's agent integration inventory when safely available.

    Herdr's CLI is session-scoped. Outside a Herdr-managed pane there is no
    caller context Helm owns, so absence here is "not safely queryable" rather
    than evidence that no integrations exist.
    """
    source = os.environ if source is None else source
    if source.get("HERDR_ENV") != "1" or shutil.which("herdr") is None:
        return None
    if source.get("HELM_PRESENTATION", "").strip().lower() not in ("", "herdr"):
        return None
    try:
        result = subprocess.run(
            ["herdr", "integration", "status"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return parse_herdr_integration_status(result.stdout)


def detect_runtime(source: Mapping[str, str] | None = None) -> AgentRuntime | None:
    """Guess the runtime this Helm session is itself running under.

    Used only as the last default, so a wrong guess still has to survive the
    executable check and can always be overridden by naming a runtime.
    """
    source = os.environ if source is None else source
    for runtime in BUILTIN_RUNTIMES:
        if any(source.get(marker) for marker in runtime.detect_env):
            return runtime
    return None


def apply_prompt(
    command: Sequence[str],
    prompt: str,
    worker_dir: str = "",
    state_dir: str = "",
    git_common_dir: str = "",
    worker_settings: str = "",
    session: str = "",
) -> list[str]:
    """Fill a launch command's placeholder slots.

    A command without them is returned unchanged: an external worker that
    reads only ``HELM_CONTEXT_FILE`` keeps working exactly as before. A path
    placeholder with no value is dropped together with the flag in front of
    it, because an empty writable root or settings file is a launch error,
    not a narrower one.
    """
    filled = {
        PROMPT_PLACEHOLDER: prompt,
        WORKER_DIR_PLACEHOLDER: worker_dir,
        STATE_DIR_PLACEHOLDER: state_dir,
        GIT_COMMON_DIR_PLACEHOLDER: git_common_dir,
        WORKER_SETTINGS_PLACEHOLDER: worker_settings,
        SESSION_PLACEHOLDER: session,
    }
    # JSON strings and arrays are valid TOML basic strings and inline arrays,
    # provided non-ASCII stays literal: ensure_ascii would write an emoji as a
    # surrogate pair of \u escapes, which TOML rejects.
    roots_toml = json.dumps(
        [root for root in (state_dir, git_common_dir) if root], ensure_ascii=False
    )
    out: list[str] = []
    for part in command:
        if WRITABLE_ROOTS_TOML_PLACEHOLDER in part:
            out.append(part.replace(WRITABLE_ROOTS_TOML_PLACEHOLDER, roots_toml))
            continue
        if part in filled and part != PROMPT_PLACEHOLDER and not filled[part]:
            if out and out[-1] in _PATH_FLAGS:
                out.pop()
            continue
        out.append(filled.get(part, part))
    return out


#: Flags whose argument is a path placeholder: dropped with it when empty.
_PATH_FLAGS = frozenset({"--add-dir", "--settings", "--session-id", "--resume"})


_SESSION_KEYS = (
    "session_id", "sessionId", "thread_id", "threadId", "chatId", "chat_id",
    "conversation_id",
)


def parse_turn_output(text: str) -> dict[str, Any]:
    """What a turn's structured output says: the session id and the final message.

    Runtimes stream one JSON object per line. Claude Code's `result` event
    carries `session_id` and `result`; Codex's `thread.started` carries
    `thread_id` and its last `agent_message` item the text; Antigravity's
    `init` event carries `conversation_id` and its closing
    `{"event": "result", "result": {...}}` the `response` (or the `error`
    a refused launch reports); anything else is read for the same keys. Lines that are not JSON are the agent's own
    words, kept as the message when nothing structured said one.
    """
    session: str | None = None
    final: str | None = None
    prose: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            if line:
                prose.append(line)
            continue
        try:
            item = json.loads(line)
        except ValueError:
            prose.append(line)
            continue
        if not isinstance(item, dict):
            continue
        for key in _SESSION_KEYS:
            value = item.get(key)
            if isinstance(value, str) and value:
                session = value
        kind = item.get("type")
        if item.get("event") == "result" and isinstance(item.get("result"), dict):
            outcome = item["result"]
            value = outcome.get("conversation_id")
            if isinstance(value, str) and value:
                session = value
            for key in ("response", "error"):
                if isinstance(outcome.get(key), str) and outcome[key].strip():
                    final = outcome[key]
                    break
        elif kind == "result" and isinstance(item.get("result"), str):
            final = item["result"]
        elif kind == "item.completed":
            inner = item.get("item")
            if isinstance(inner, dict) and inner.get("type") == "agent_message" and isinstance(inner.get("text"), str):
                final = inner["text"]
        elif kind == "assistant":
            message = item.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                texts = [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                if texts:
                    final = "\n".join(t for t in texts if isinstance(t, str))
    if final is None and prose:
        final = "\n".join(prose[-20:])
    return {"session_id": session, "text": final or ""}


def turn_display_line(raw: str) -> str | None:
    """One readable line for the pane from one streamed JSON event, or None."""
    line = raw.strip()
    if not line.startswith("{"):
        return raw.rstrip("\n") or None
    try:
        item = json.loads(line)
    except ValueError:
        return raw.rstrip("\n")
    if not isinstance(item, dict):
        return None
    # Antigravity's stream is keyed by `event` and carries no `type`; a line
    # with both belongs to the type-based shapes below.
    if item.get("event") is not None and "type" not in item:
        return _antigravity_display_line(item)
    kind = item.get("type")
    if kind == "assistant":
        message = item.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            parts = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"].strip())
                elif block.get("type") == "tool_use":
                    name = block.get("name") or "tool"
                    hint = ""
                    inputs = block.get("input") if isinstance(block.get("input"), dict) else {}
                    for key in ("command", "file_path", "pattern", "description"):
                        if isinstance(inputs.get(key), str):
                            hint = inputs[key][:100]
                            break
                    parts.append(f"▶ {name}{': ' + hint if hint else ''}")
            return "\n".join(p for p in parts if p) or None
        return None
    if kind == "result":
        cost = item.get("total_cost_usd")
        turns = item.get("num_turns")
        return (
            "■ turn finished"
            + (f", {turns} model turns" if isinstance(turns, int) else "")
            + (f", ${cost:.2f}" if isinstance(cost, (int, float)) else "")
        )
    if kind == "item.completed":
        inner = item.get("item")
        if isinstance(inner, dict) and inner.get("type") == "agent_message" and isinstance(inner.get("text"), str):
            return inner["text"].strip() or None
        if isinstance(inner, dict) and inner.get("type") == "command_execution":
            return f"▶ {str(inner.get('command') or '')[:100]}"
    return None


def _antigravity_display_line(item: Mapping[str, Any]) -> str | None:
    """One pane line from Antigravity's `{"event": ...}` stream, or None.

    Its agent text arrives as small `text_delta` fragments, which would print
    one ragged line each, so the pane shows tool calls as they start and the
    whole response once the turn's `result` event carries it.
    """
    event = item.get("event")
    if event == "step_update":
        step = item.get("step_update")
        if not isinstance(step, dict) or step.get("step_type") != "tool" or step.get("state") != "ACTIVE":
            return None
        name = step.get("tool_name") or "tool"
        info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        hint = next((value[:100] for value in params.values() if isinstance(value, str) and value), "")
        return f"▶ {name}{': ' + hint if hint else ''}"
    if event == "result":
        outcome = item.get("result") if isinstance(item.get("result"), dict) else {}
        text = next(
            (outcome[key].strip() for key in ("response", "error")
             if isinstance(outcome.get(key), str) and outcome[key].strip()),
            "",
        )
        turns = outcome.get("num_turns")
        closing = "■ turn finished" + (f", {turns} model turns" if isinstance(turns, int) else "")
        return f"{text}\n{closing}" if text else closing
    return None


def wants_prompt(command: Sequence[str]) -> bool:
    return PROMPT_PLACEHOLDER in command
