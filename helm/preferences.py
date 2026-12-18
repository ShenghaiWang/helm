"""Root-local operator preferences.

Helm the product is generic. What one installation should default to -- which
agent runtime, which model, which runtimes are too expensive to start, which
model families may only run on certain runtimes -- is not generic: it is one
operator's decision about their own machine, their own credentials, and their
own bill. Committing those choices into the repository would ship them to
everybody who clones it, and hard-coding them into Helm would make a preference
look like a product invariant.

So they live in one file at the Helm root, ``preferences.json``, which is
ignored by Git. The tracked repository carries the schema, the mechanism, the
CLI, the docs and the tests; it never carries an operator's answers.

Three properties are load-bearing:

**A project cannot supply or weaken them.** The file is read from the Helm root
and nowhere else. A managed project's ``.helm/project.json`` is untrusted
guidance -- it may make a choice *more* specific (pin its own agent or model),
never wider, and it can neither add an exclusion nor remove one.

**It is not a credential store.** Every supported key is enumerated below and
every value passes the same narrow validator a runtime or model id passes
anywhere else in Helm. There is no free-text field, no ``env`` block, and no
passthrough map. An unknown key is an error naming the known keys rather than
data Helm carries around, which is what keeps ``helm prefs show`` from ever
becoming a way to print a secret somebody parked here.

**It is versioned.** ``version`` is required and is checked, so a file written
by a later build is refused with a clear message instead of being half
understood.
"""

from __future__ import annotations

import re

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import runtimes
from .values import REVIEW_SKILL_SETS, SKILL_SETS

#: The file, always directly at the Helm root. `HELM_PREFERENCES_FILE` points
#: somewhere else, which is what the test suite uses; it is not a way for a
#: project to supply one, because a project never sets the coordinator's
#: environment.
PREFERENCES_FILENAME = "preferences.json"
PREFERENCES_ENV = "HELM_PREFERENCES_FILE"

#: Bumped only when an older document would be misread by this build. Loading
#: refuses a version it does not know rather than guessing at the difference.
PREFERENCES_VERSION = 1
SUPPORTED_VERSIONS = (1,)

#: These are small documents by construction -- a handful of ids. A file far
#: larger than that is not a preferences file, and reading it before finding
#: out is how a parser becomes a denial-of-service surface.
MAX_BYTES = 64 * 1024


class PreferencesError(Exception):
    """A preferences file that cannot be trusted to mean what it says."""


# ---------- the supported keys ----------
#
# One flat, dotted key per setting, because that is what the CLI takes and what
# the errors name. `model.runtimes.<family>` is the one templated key: its tail
# is a model-family id from the generic classifier in `runtimes`, so the set of
# valid keys grows with the classifier rather than with a second list here.

KEY_AGENT_DEFAULT = "agent.default"
KEY_AGENT_EXCLUDE = "agent.exclude"
KEY_MODEL_DEFAULT = "model.default"
KEY_MODEL_RUNTIMES = "model.runtimes"
KEY_MODEL_FREE = "model.free"
KEY_MODEL_EXCLUDE = "model.exclude"
KEY_EFFORT_DEFAULT = "effort.default"
KEY_EFFORT_RUNTIMES = "effort.runtimes"
KEY_REVIEW_AGENT = "review.agent"
KEY_REVIEW_MODEL = "review.model"
KEY_CLEANUP_AFTER_MERGE = "cleanup.after_merge"
KEY_EXECUTION_TURNS = "execution.turns"
KEY_EVIDENCE_STANDARD = "evidence.standard"
KEY_MODEL_PRICES = "model.prices"
KEY_SKILL_SETS = "skills.sets"
KEY_REVIEW_SKILL_SET = "review.skill_set"
KEY_ORCA_PROJECTS = "orca.register_projects"

#: What `orca.register_projects` takes besides project ids: every project
#: whose space lives in Orca (the default when unset), or none of them.
ORCA_PROJECTS_ALL, ORCA_PROJECTS_NONE = "all", "none"
_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

#: What `execution.turns` understands. "on" runs every worker this root
#: starts as a series of non-interactive turns that share one agent session
#: -- the pane displays, and is never typed into. "off" keeps the interactive
#: session Helm has always used.
EXECUTION_TURNS_VALUES = ("on", "off")

#: The whole vocabulary `model.free` understands. Deliberately enumerated:
#: a narrow preference cannot be stretched into a standing order to downgrade
#: work, and an unknown value is refused rather than half-understood.
FREE_MODEL_VALUES = ("prefer", "off")

#: What `cleanup.after_merge` understands. "auto" lets a clean local merge
#: shed its own worktree and branch immediately -- ONLY when the merge just
#: fast-forwarded, so the branch is provably contained in the base and the
#: residue holds nothing. "ask" keeps the shipped default: cleanup waits for
#: the commander's explicit word.
CLEANUP_AFTER_MERGE_VALUES = ("auto", "ask")

#: `record` keeps the evidence gate for critical tasks only; `require` approves a
#: standard task, too, only on a recorded and counted suite run.
EVIDENCE_STANDARD_VALUES = ("record", "require")

#: key -> (takes a list?, one-line description). Printed by `helm prefs keys`
#: and quoted in every "unknown key" error, so this is the documentation.
SUPPORTED_KEYS: dict[str, tuple[bool, str]] = {
    KEY_AGENT_DEFAULT: (
        False,
        "root default agent runtime, below a task choice and a project pin",
    ),
    KEY_AGENT_EXCLUDE: (
        True,
        "agent runtimes this root will not start at all (a cost/safety limit)",
    ),
    KEY_MODEL_DEFAULT: (
        False,
        "root default model, below a task choice and a project pin",
    ),
    KEY_MODEL_EXCLUDE: (
        True,
        "exact model ids this root will never use, whatever a runtime's own "
        "catalogue advertises (a model the account cannot actually run)",
    ),
    KEY_EFFORT_DEFAULT: (
        False,
        "root default reasoning effort, below a task choice and a project pin "
        "(runtimes that cannot express one refuse rather than drop it)",
    ),
    f"{KEY_EFFORT_RUNTIMES}.<runtime>": (
        True,
        "teach this root how a runtime takes effort: flag:<name>:<levels>, "
        "config:<key>:<levels>, or model::<level>=<id>,... for a runtime that "
        "expresses depth by swapping models",
    ),
    f"{KEY_MODEL_RUNTIMES}.<family>": (
        True,
        "restrict a model family to named runtimes; families: "
        + ", ".join(runtimes.model_family_ids()),
    ),
    f"{KEY_MODEL_PRICES}.<model>": (
        False,
        "what one model costs, in USD per million tokens: in=<n>,out=<n>"
        "[,cache_read=<n>][,cache_write=<n>]; the ledger and `task cost` price "
        "a transcript with it, and a model with no price stays in tokens only; "
        "`model.prices.*` is the flat rate for every model not priced by name",
    ),
    KEY_REVIEW_AGENT: (
        False,
        "runtime this root reviews on, below an explicit --reviewer-agent and "
        "above automatic selection (independence is still enforced: a reviewer "
        "that would match the author is refused, not silently accepted)",
    ),
    KEY_REVIEW_MODEL: (
        False,
        "model every reviewer on this root runs, below an explicit --reviewer-model "
        "and above a project pin or model.default, which describe what authors run "
        "('runtime' leaves it to the reviewer runtime's own default); a reviewer "
        "on the author's own model is still refused",
    ),
    KEY_REVIEW_SKILL_SET: (
        False,
        "skill set every reviewer on this root reviews by, below an explicit "
        "`helm review --skill-set` (known: " + ", ".join(REVIEW_SKILL_SETS) + "); "
        "it must also be enabled in skills.sets; default none",
    ),
    KEY_CLEANUP_AFTER_MERGE: (
        False,
        "shed a merged task's worktree and branch immediately after a clean "
        "fast-forward merge (values: auto, ask); default ask keeps cleanup "
        "behind the commander's word",
    ),
    KEY_EXECUTION_TURNS: (
        False,
        "run workers as non-interactive turns that share one agent session, so "
        "nothing is ever typed into a pane (values: on, off); default off keeps "
        "the interactive session; a project pins its own with \"execution\"",
    ),
    KEY_EVIDENCE_STANDARD: (
        False,
        "whether a standard-shaped task is approved only on a recorded, counted "
        "suite run like a critical one (values: record, require); default record "
        "keeps the gate for critical and records counts for the rest",
    ),
    KEY_SKILL_SETS: (
        True,
        "engineering skill sets a task lead may name per task with --skill-set "
        "(known: " + ", ".join(SKILL_SETS) + "); default none offered",
    ),
    KEY_ORCA_PROJECTS: (
        True,
        "which projects whose space lives in Orca get their own Orca project "
        "entry, with each task's worktree beside it (values: all, none, or "
        "project ids); default all; a project left out keeps one Helm folder entry",
    ),
    KEY_MODEL_FREE: (
        False,
        "prefer an explicitly-free model when the dispatcher judges it competent; "
        "fit is always filtered before cost, and a pin always wins (values: "
        + ", ".join(FREE_MODEL_VALUES)
        + ")",
    ),
}


def key_help() -> list[str]:
    return [f"{key} -- {text}" for key, (_, text) in SUPPORTED_KEYS.items()]


def _unknown_key(key: str) -> PreferencesError:
    return PreferencesError(
        f"unknown preference key: {key}. Supported keys: "
        + ", ".join(SUPPORTED_KEYS)
    )


def split_model_runtimes_key(key: str) -> str | None:
    """Return the family a `model.runtimes.<family>` key names, or None."""
    prefix = f"{KEY_MODEL_RUNTIMES}."
    if not key.startswith(prefix):
        return None
    family = key[len(prefix) :]
    if family not in runtimes.model_family_ids():
        raise PreferencesError(
            f"unknown model family: {family}. Known families: "
            + ", ".join(runtimes.model_family_ids())
        )
    return family


def split_effort_runtimes_key(key: str) -> str | None:
    """Return the runtime an `effort.runtimes.<runtime>` key names, or None.

    Deliberately not checked against the built-in list: the whole point of
    this key is teaching a root a runtime Helm does not ship.
    """
    prefix = f"{KEY_EFFORT_RUNTIMES}."
    if not key.startswith(prefix):
        return None
    runtime_id = key[len(prefix):]
    if not runtime_id or not _SAFE_ARGUMENT.fullmatch(runtime_id):
        raise PreferencesError(f"not a usable runtime id: {runtime_id!r}")
    return runtime_id


#: The one price key that is not a model id: the flat rate for every model
#: the root has not priced by name.
ANY_MODEL_PRICE = "*"


def split_model_prices_key(key: str) -> str | None:
    """Return the model id a `model.prices.<model>` key names, or None."""
    prefix = f"{KEY_MODEL_PRICES}."
    if not key.startswith(prefix):
        return None
    tail = key[len(prefix):]
    if tail == ANY_MODEL_PRICE:
        return tail
    try:
        return runtimes.validate_model_id(tail)
    except ValueError as exc:
        raise PreferencesError(f"{key}: {exc}") from exc


def takes_list(key: str) -> bool:
    if key in SUPPORTED_KEYS:
        return SUPPORTED_KEYS[key][0]
    if split_model_runtimes_key(key) is not None:
        return True
    if split_effort_runtimes_key(key) is not None:
        return False
    if split_model_prices_key(key) is not None:
        return False
    raise _unknown_key(key)


# ---------- the loaded value ----------


@dataclass(frozen=True)
class Preferences:
    """One root's operator preferences, already validated.

    ``present`` is False for a root with no file, and that is the shipped
    default: generic Helm imposes no operator choice at all. Every consumer
    therefore has to behave sensibly against an empty instance, which is what
    keeps "no preferences" a supported configuration rather than an untested
    one.
    """

    path: Path | None = None
    present: bool = False
    default_agent: str | None = None
    default_model: str | None = None
    default_effort: str | None = None
    #: runtime id -> (mechanism, argument, levels). A shipped capability is a
    #: default, not a limit: CLIs add flags and models add levels between Helm
    #: releases, and a root that cannot say so locally would have to wait for
    #: one.
    effort_runtimes: Mapping[str, tuple[str, str, frozenset[str]]] = field(
        default_factory=dict
    )
    excluded_agents: frozenset[str] = frozenset()
    #: Exact model ids this root refuses, whatever a runtime advertises.
    #:
    #: Distinct from `model.runtimes`, which says WHERE a family may run. This
    #: says a specific id is unusable here at all. It exists because a
    #: runtime's own catalogue can list a model the account cannot actually
    #: reach: `opencode models` advertises `openai/gpt-5.4`, and selecting it
    #: fails with "not supported when using Codex with a ChatGPT account".
    #: Helm was doing the right thing -- enumerating what the machine reports
    #: rather than inventing an id -- and the enumeration was wrong.
    #:
    #: The failure is why this is worth a preference rather than a note. The
    #: launch succeeds, the agent prints the refusal and then idles: alive to
    #: every liveness check, reporting nothing, until the stall detector gives
    #: up ~1,600s later. Nine reviewer tasks on this root drew that model.
    excluded_models: frozenset[str] = frozenset()
    #: The runtime this root reviews on. A standing answer to "who checks the
    #: work", which otherwise had to be repeated to every foreman and was
    #: silently lost whenever one died mid-instruction -- twice in one morning,
    #: both times landing a review on a runtime the commander had not chosen.
    #: It never overrides an explicit `--reviewer-agent`, and it never buys a
    #: reviewer past the independence rule: naming the author's own runtime
    #: here still yields a same-agent review, labelled as the weak check it is.
    review_agent: str | None = None
    #: The model reviewers run. A project pin and `model.default` describe
    #: what authors run, so a reviewer that inherited them ran the author's
    #: model -- which the independence check then refuses. This is the
    #: standing reviewer answer, so a lead's plain `helm review` still works.
    review_model: str | None = None
    #: The skill set reviewers work by, one of `skill_sets` with a review
    #: method. Unset is the shipped default: a reviewer reads the diff.
    review_skill_set: str | None = None
    model_runtimes: Mapping[str, frozenset[str]] = field(default_factory=dict)
    #: USD per million tokens by model id -- in, out, cache_read, cache_write.
    #: A dated catalogue fact, so it lives here and never in tracked code. A
    #: model with no entry is reported in tokens only, never guessed at.
    model_prices: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    #: `prefer` asks the dispatcher to prefer an explicitly-free model it has
    #: judged competent; `off` records the opposite, explicitly; None is the
    #: shipped default of no opinion. Never a model id and never an order.
    free_model: str | None = None
    cleanup_after_merge: str | None = None
    execution_turns: str | None = None
    #: "require" approves a standard task only on a recorded, counted suite
    #: run, as a critical one; "record" (the default) leaves that gate to
    #: critical and only insists that recorded evidence says what ran.
    evidence_standard: str | None = None
    #: The skill sets a task may name on this root. Empty is the shipped
    #: default: a generic Helm offers no working method at all.
    skill_sets: frozenset[str] = frozenset()
    #: `orca.register_projects`: None is the shipped default (every project
    #: whose space lives in Orca); otherwise ("all",), ("none",) or ids.
    orca_projects: tuple[str, ...] | None = None

    def registers_orca_project(self, project_id: str) -> bool:
        """Whether a project's Orca space gets its own Orca project entry."""
        chosen = self.orca_projects
        if chosen is None or chosen == (ORCA_PROJECTS_ALL,):
            return True
        return project_id in chosen

    def constraint_for(self, model: str | None) -> tuple[str, frozenset[str]] | None:
        """The family restriction that applies to a model, if any is enabled.

        Absent a restriction this returns None, and nothing anywhere refuses a
        launch: the classifier in ``runtimes`` is generic technical metadata,
        and metadata alone never rejects anything. Rejection needs a root to
        have asked for it.
        """
        for family in runtimes.model_families(model):
            allowed = self.model_runtimes.get(family)
            if allowed:
                return family, allowed
        return None

    def document(self) -> dict[str, Any]:
        """The on-disk shape, omitting anything unset."""
        document: dict[str, Any] = {"version": PREFERENCES_VERSION}
        agent: dict[str, Any] = {}
        if self.default_agent:
            agent["default"] = self.default_agent
        if self.excluded_agents:
            agent["exclude"] = sorted(self.excluded_agents)
        if agent:
            document["agent"] = agent
        model: dict[str, Any] = {}
        if self.default_model:
            model["default"] = self.default_model
        if self.model_runtimes:
            model["runtimes"] = {
                family: sorted(allowed)
                for family, allowed in sorted(self.model_runtimes.items())
            }
        if self.excluded_models:
            model["exclude"] = sorted(self.excluded_models)
        if self.free_model:
            model["free"] = self.free_model
        if self.model_prices:
            model["prices"] = {
                model_id: _price_spec(rates)
                for model_id, rates in sorted(self.model_prices.items())
            }
        if self.cleanup_after_merge:
            document["cleanup"] = {"after_merge": self.cleanup_after_merge}
        if self.execution_turns:
            document["execution"] = {"turns": self.execution_turns}
        if self.evidence_standard:
            document["evidence"] = {"standard": self.evidence_standard}
        if self.skill_sets:
            document["skills"] = {"sets": sorted(self.skill_sets)}
        if self.orca_projects is not None:
            document["orca"] = {"register_projects": list(self.orca_projects)}
        if model:
            document["model"] = model
        review: dict[str, Any] = {}
        if self.review_agent:
            review["agent"] = self.review_agent
        if self.review_model:
            review["model"] = self.review_model
        if self.review_skill_set:
            review["skill_set"] = self.review_skill_set
        if review:
            document["review"] = review
        effort: dict[str, Any] = {}
        if self.default_effort:
            effort["default"] = self.default_effort
        if self.effort_runtimes:
            effort["runtimes"] = {
                runtime_id: _effort_spec(mechanism, argument, levels)
                for runtime_id, (mechanism, argument, levels)
                in sorted(self.effort_runtimes.items())
            }
        if effort:
            document["effort"] = effort
        return document

    def price_for(self, model_id: str | None) -> Mapping[str, float] | None:
        """The rates for a model id: an exact entry, else the longest prefix.

        Transcripts name dated ids and a root prices a family, so
        `model.prices.some-model-5` covers `some-model-5-20260101`. Nothing is
        ever guessed across families: no entry means no price.
        """
        if not self.model_prices:
            return None
        if model_id:
            exact = self.model_prices.get(model_id)
            if exact is not None:
                return exact
            candidates = [
                key for key in self.model_prices
                if key != ANY_MODEL_PRICE and model_id.startswith(key)
            ]
            if candidates:
                return self.model_prices[max(candidates, key=len)]
        # The flat rate covers every model not priced by name -- including a
        # transcript turn that carries no model name at all.
        return self.model_prices.get(ANY_MODEL_PRICE)

    def entries(self) -> list[tuple[str, str]]:
        """Every set preference as (key, printable value), for `prefs show`.

        Built from the validated fields rather than from the raw document, so
        nothing that was not understood can be printed back out.
        """
        rows: list[tuple[str, str]] = []
        if self.default_agent:
            rows.append((KEY_AGENT_DEFAULT, self.default_agent))
        if self.excluded_agents:
            rows.append((KEY_AGENT_EXCLUDE, ", ".join(sorted(self.excluded_agents))))
        if self.excluded_models:
            rows.append((KEY_MODEL_EXCLUDE, ", ".join(sorted(self.excluded_models))))
        if self.default_model:
            rows.append((KEY_MODEL_DEFAULT, self.default_model))
        for family, allowed in sorted(self.model_runtimes.items()):
            rows.append((f"{KEY_MODEL_RUNTIMES}.{family}", ", ".join(sorted(allowed))))
        for model_id, rates in sorted(self.model_prices.items()):
            rows.append((f"{KEY_MODEL_PRICES}.{model_id}", _price_spec(rates)))
        if self.free_model:
            rows.append((KEY_MODEL_FREE, self.free_model))
        if self.cleanup_after_merge:
            rows.append((KEY_CLEANUP_AFTER_MERGE, self.cleanup_after_merge))
        if self.execution_turns:
            rows.append((KEY_EXECUTION_TURNS, self.execution_turns))
        if self.evidence_standard:
            rows.append((KEY_EVIDENCE_STANDARD, self.evidence_standard))
        if self.skill_sets:
            rows.append((KEY_SKILL_SETS, ", ".join(sorted(self.skill_sets))))
        if self.orca_projects is not None:
            rows.append((KEY_ORCA_PROJECTS, ", ".join(self.orca_projects)))
        if self.review_agent:
            rows.append((KEY_REVIEW_AGENT, self.review_agent))
        if self.review_model:
            rows.append((KEY_REVIEW_MODEL, self.review_model))
        if self.review_skill_set:
            rows.append((KEY_REVIEW_SKILL_SET, self.review_skill_set))
        if self.default_effort:
            rows.append((KEY_EFFORT_DEFAULT, self.default_effort))
        for runtime_id, (mechanism, argument, levels) in sorted(
            self.effort_runtimes.items()
        ):
            rows.append((
                f"{KEY_EFFORT_RUNTIMES}.{runtime_id}",
                _effort_spec(mechanism, argument, levels),
            ))
        return rows


EMPTY = Preferences()


# ---------- locating, reading, validating ----------


def preferences_path(
    helm_root: Path | None, source: Mapping[str, str] | None = None
) -> Path | None:
    source = os.environ if source is None else source
    override = source.get(PREFERENCES_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if helm_root is None:
        return None
    return Path(helm_root) / PREFERENCES_FILENAME


def load(path: Path | None) -> Preferences:
    """Read and validate one preferences file; absence is not an error."""
    if path is None or not path.exists():
        return Preferences(path=path)
    if path.is_symlink():
        # Same rule as every other Helm-owned path: a symlink is a way to make
        # the root read a file somebody else controls.
        raise PreferencesError(f"preferences file must not be a symlink: {path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PreferencesError(f"cannot read preferences {path}: {exc}") from exc
    if len(raw) > MAX_BYTES:
        raise PreferencesError(
            f"preferences file is too large ({len(raw)} bytes, limit {MAX_BYTES}): {path}"
        )
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PreferencesError(f"cannot parse preferences {path}: {exc}") from exc
    return _from_document(document, path)


def _from_document(document: Any, path: Path | None) -> Preferences:
    where = f" in {path}" if path else ""
    if not isinstance(document, dict):
        raise PreferencesError(f"preferences must be a JSON object{where}")
    version = document.get("version")
    if version is None:
        raise PreferencesError(
            f"preferences must state a version{where}; this build writes "
            f"version {PREFERENCES_VERSION}"
        )
    if version not in SUPPORTED_VERSIONS:
        raise PreferencesError(
            f"unsupported preferences version {version!r}{where}; this build "
            f"understands {', '.join(str(item) for item in SUPPORTED_VERSIONS)}"
        )
    _reject_unknown(
        document,
        {"version", "agent", "model", "effort", "execution", "review", "cleanup", "evidence", "skills",
         "orca"},
        "",
        where,
    )

    skills = _object(document.get("skills"), "skills", where)
    _reject_unknown(skills, {"sets"}, "skills", where)
    listed_sets = _list(skills.get("sets"), KEY_SKILL_SETS, where)
    unknown_sets = [item for item in listed_sets if not isinstance(item, str) or item not in SKILL_SETS]
    if unknown_sets:
        raise PreferencesError(
            f"unknown skill set {', '.join(map(repr, unknown_sets))} in "
            f"{KEY_SKILL_SETS}{where}; known: " + ", ".join(SKILL_SETS)
        )
    skill_sets = frozenset(listed_sets)

    agent = _object(document.get("agent"), "agent", where)
    _reject_unknown(agent, {"default", "exclude"}, "agent", where)
    default_agent = (
        _agent_id(agent["default"], "agent.default", where)
        if agent.get("default") is not None
        else None
    )
    excluded = frozenset(
        _agent_id(item, "agent.exclude", where)
        for item in _list(agent.get("exclude"), "agent.exclude", where)
    )

    effort = _object(document.get("effort"), "effort", where)
    _reject_unknown(effort, {"default", "runtimes"}, "effort", where)
    effort_runtimes = _effort_runtimes(
        _object(effort.get("runtimes"), "effort.runtimes", where), where
    )
    default_effort = (
        _effort_level(effort["default"], "effort.default", where)
        if effort.get("default") is not None
        else None
    )

    review = _object(document.get("review"), "review", where)
    _reject_unknown(review, {"agent", "model", "skill_set"}, "review", where)
    review_model = (
        _model_id(review["model"], KEY_REVIEW_MODEL, where)
        if review.get("model") is not None
        else None
    )
    review_agent = (
        _agent_id(review["agent"], "review.agent", where)
        if review.get("agent") is not None
        else None
    )
    review_skill_set = review.get("skill_set")
    if review_skill_set is not None:
        if review_skill_set not in REVIEW_SKILL_SETS:
            raise PreferencesError(
                f"{KEY_REVIEW_SKILL_SET}{where} must be one of "
                f"{', '.join(REVIEW_SKILL_SETS)}; got {review_skill_set!r}"
            )
        if review_skill_set not in skill_sets:
            raise PreferencesError(
                f"{KEY_REVIEW_SKILL_SET}{where} names {review_skill_set}, which "
                f"{KEY_SKILL_SETS} does not enable; enable it first with: helm "
                f"prefs set {KEY_SKILL_SETS} {' '.join(sorted({*skill_sets, review_skill_set}))}"
            )

    orca = _object(document.get("orca"), "orca", where)
    _reject_unknown(orca, {"register_projects"}, "orca", where)
    orca_projects = (
        _orca_projects(orca["register_projects"], where)
        if orca.get("register_projects") is not None
        else None
    )

    cleanup = _object(document.get("cleanup"), "cleanup", where)
    _reject_unknown(cleanup, {"after_merge"}, "cleanup", where)
    cleanup_after_merge = None
    if cleanup.get("after_merge") is not None:
        value = cleanup["after_merge"]
        if not isinstance(value, str) or value not in CLEANUP_AFTER_MERGE_VALUES:
            raise PreferencesError(
                f"cleanup.after_merge{where} must be one of "
                + ", ".join(repr(v) for v in CLEANUP_AFTER_MERGE_VALUES)
                + f", not {value!r}"
            )
        cleanup_after_merge = value

    execution = _object(document.get("execution"), "execution", where)
    _reject_unknown(execution, {"turns"}, "execution", where)
    execution_turns = None
    if execution.get("turns") is not None:
        value = execution["turns"]
        if not isinstance(value, str) or value not in EXECUTION_TURNS_VALUES:
            raise PreferencesError(
                f"execution.turns{where} must be one of "
                + ", ".join(repr(v) for v in EXECUTION_TURNS_VALUES)
                + f", not {value!r}"
            )
        execution_turns = value

    evidence = _object(document.get("evidence"), "evidence", where)
    _reject_unknown(evidence, {"standard"}, "evidence", where)
    evidence_standard = None
    if evidence.get("standard") is not None:
        value = evidence["standard"]
        if not isinstance(value, str) or value not in EVIDENCE_STANDARD_VALUES:
            raise PreferencesError(
                f"evidence.standard{where} must be one of "
                + ", ".join(repr(v) for v in EVIDENCE_STANDARD_VALUES)
                + f", not {value!r}"
            )
        evidence_standard = value

    model = _object(document.get("model"), "model", where)
    _reject_unknown(model, {"default", "runtimes", "free", "exclude", "prices"}, "model", where)
    default_model = (
        _model_id(model["default"], "model.default", where)
        if model.get("default") is not None
        else None
    )
    free_model = (
        _free_value(model["free"], "model.free", where)
        if model.get("free") is not None
        else None
    )
    runtimes_by_family: dict[str, frozenset[str]] = {}
    families = _object(model.get("runtimes"), "model.runtimes", where)
    for family, allowed in families.items():
        if family not in runtimes.model_family_ids():
            raise PreferencesError(
                f"unknown model family model.runtimes.{family}{where}. Known "
                "families: " + ", ".join(runtimes.model_family_ids())
            )
        names = frozenset(
            _agent_id(item, f"model.runtimes.{family}", where)
            for item in _list(allowed, f"model.runtimes.{family}", where)
        )
        if not names:
            raise PreferencesError(
                f"model.runtimes.{family}{where} must name at least one runtime; "
                "an empty list would forbid every launch of that family rather "
                "than restricting it. Remove the key instead."
            )
        runtimes_by_family[family] = names
    prices_by_model: dict[str, dict[str, float]] = {}
    for model_id, spec in _object(model.get("prices"), "model.prices", where).items():
        name = f"model.prices.{model_id}"
        priced_id = model_id if model_id == ANY_MODEL_PRICE else _model_id(model_id, name, where)
        prices_by_model[priced_id] = _parse_price(spec, name, where)

    excluded_models = frozenset(
        # Validated as model ids, exactly like `model.default`. An exclusion
        # that accepted anything would let a typo sit in the file looking like
        # a restriction while excluding nothing.
        _model_id(item, "model.exclude", where)
        for item in _list(model.get("exclude"), "model.exclude", where)
    )

    return Preferences(
        path=path,
        present=True,
        default_agent=default_agent,
        default_model=default_model,
        excluded_agents=excluded,
        excluded_models=excluded_models,
        review_agent=review_agent,
        review_model=review_model,
        review_skill_set=review_skill_set,
        model_runtimes=runtimes_by_family,
        model_prices=prices_by_model,
        free_model=free_model,
        cleanup_after_merge=cleanup_after_merge,
        execution_turns=execution_turns,
        evidence_standard=evidence_standard,
        skill_sets=skill_sets,
        orca_projects=orca_projects,
        default_effort=default_effort,
        effort_runtimes=effort_runtimes,
    )


def _reject_unknown(
    section: Mapping[str, Any], known: set[str], prefix: str, where: str
) -> None:
    """Refuse a key nobody wrote support for, naming what is supported.

    An allowlist rather than an ignore, deliberately. Silently dropping an
    unrecognised field means a typo'd exclusion reads as "no exclusion", and a
    cost limit that quietly does nothing is worse than one that fails to load.
    It is also what stops this file accumulating a field somebody parks a
    credential in.
    """
    unknown = sorted(set(section) - known)
    if unknown:
        named = ", ".join(f"{prefix}.{key}" if prefix else key for key in unknown)
        supported = ", ".join(
            f"{prefix}.{key}" if prefix else key for key in sorted(known)
        )
        raise PreferencesError(
            f"unknown preference field(s){where}: {named}. Supported here: {supported}"
        )


def _object(value: Any, name: str, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise PreferencesError(f"{name}{where} must be an object")
    return value


def _list(value: Any, name: str, where: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise PreferencesError(f"{name}{where} must be a list of strings")
    return value


def _orca_projects(value: Any, where: str) -> tuple[str, ...]:
    listed = _list(value, KEY_ORCA_PROJECTS, where)
    if not listed:
        raise PreferencesError(
            f"{KEY_ORCA_PROJECTS}{where} must name at least one value; use "
            f"{ORCA_PROJECTS_NONE} to register no project, or unset it"
        )
    bad = [item for item in listed if not isinstance(item, str) or not _PROJECT_ID.fullmatch(item)]
    if bad:
        raise PreferencesError(
            f"{KEY_ORCA_PROJECTS}{where} takes all, none or project ids; "
            f"not {', '.join(map(repr, bad))}"
        )
    words = {ORCA_PROJECTS_ALL, ORCA_PROJECTS_NONE}.intersection(listed)
    if words and len(listed) > 1:
        raise PreferencesError(
            f"{KEY_ORCA_PROJECTS}{where}: {' and '.join(sorted(words))} stands alone, "
            "never beside project ids"
        )
    return tuple(sorted(set(listed)))


def _agent_id(value: Any, name: str, where: str) -> str:
    try:
        return runtimes.validate_agent_id(value)
    except ValueError as exc:
        raise PreferencesError(f"{name}{where}: {exc}") from exc


#: Same list as core's EFFORT_LEVELS. Kept here too because preferences must
#: refuse an unusable value at load, before anything tries to launch with it.
_SAFE_ARGUMENT = re.compile(r"[A-Za-z0-9._-]{1,64}")

EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")


PRICE_FIELDS = ("in", "out", "cache_read", "cache_write")
#: USD per million tokens above this is a typo, not a price.
PRICE_CEILING = 100_000.0


def _parse_price(value: Any, name: str, where: str) -> dict[str, float]:
    """`in=<n>,out=<n>[,cache_read=<n>][,cache_write=<n>]` into rates."""
    if not isinstance(value, str) or not value.strip():
        raise PreferencesError(
            f"{name}{where} must be a string like in=1,out=5,cache_read=0.1,cache_write=1.25"
        )
    rates: dict[str, float] = {}
    for part in value.split(","):
        field_name, sep, amount = part.strip().partition("=")
        if not sep or field_name not in PRICE_FIELDS:
            raise PreferencesError(
                f"{name}{where}: {part.strip()!r} is not one of "
                + ", ".join(f"{item}=<usd per million tokens>" for item in PRICE_FIELDS)
            )
        if field_name in rates:
            raise PreferencesError(f"{name}{where}: {field_name} given twice")
        try:
            number = float(amount)
        except ValueError:
            raise PreferencesError(f"{name}{where}: {field_name} must be a number, not {amount!r}") from None
        if not (0 <= number <= PRICE_CEILING) or number != number:
            raise PreferencesError(f"{name}{where}: {field_name} must be between 0 and {PRICE_CEILING:g}")
        rates[field_name] = number
    for required in ("in", "out"):
        if required not in rates:
            raise PreferencesError(f"{name}{where} must give {required}=<usd per million tokens>")
    return rates


def _price_spec(rates: Mapping[str, float]) -> str:
    return ",".join(f"{field_name}={rates[field_name]:g}" for field_name in PRICE_FIELDS if field_name in rates)


def _effort_spec(mechanism: str, argument: str, levels) -> str:
    """Render a taught capability back into the string a root wrote.

    Round-tripping matters: `prefs set` reloads the whole document through
    the same validator, so a field this cannot spell would be silently
    dropped on the next write of any other key.
    """
    if mechanism == "model":
        pairs = ",".join(f"{level}={model}" for level, model in sorted(levels))
        return f"model::{pairs}"
    return f"{mechanism}:{argument}:{','.join(sorted(levels))}"


def _effort_runtimes(
    section: Mapping[str, Any], where: str
) -> dict[str, tuple[str, str, frozenset[str]]]:
    """Parse locally-taught effort capabilities.

    Spelled `<mechanism>:<argument>:<level>,<level>...` so the whole
    declaration is one narrow string with no free-text field: mechanism is one
    of two words, argument is a flag or config key, and levels are validated
    against the same vocabulary as everywhere else. A root can teach this
    installation a new agent's flag without waiting for a Helm release, and
    still cannot smuggle a command into a launch.
    """
    parsed: dict[str, tuple[str, str, frozenset[str]]] = {}
    for runtime_id, value in section.items():
        spec = str(value or "").strip()
        parts = spec.split(":")
        if len(parts) != 3:
            raise PreferencesError(
                f"{where}: effort.runtimes.{runtime_id} must be "
                "'flag:<name>:<levels>' or 'config:<key>:<levels>'"
            )
        mechanism, argument, levels = (part.strip() for part in parts)
        if mechanism == "model":
            # A runtime with no effort setting that expresses depth by running
            # a different model. Spelled model::<level>=<id>,<level>=<id> --
            # the middle field is empty because there is no flag to name.
            mapping: dict[str, str] = {}
            for pair in levels.split(","):
                if not pair.strip():
                    continue
                level, _, model_id = pair.partition("=")
                if not model_id.strip():
                    raise PreferencesError(
                        f"{where}: effort.runtimes.{runtime_id} model mapping "
                        f"{pair!r} must be <level>=<model-id>"
                    )
                mapping[_effort_level(level, f"effort.runtimes.{runtime_id}", where)] = (
                    _model_id(model_id.strip(), f"effort.runtimes.{runtime_id}", where)
                )
            if not mapping:
                raise PreferencesError(
                    f"{where}: effort.runtimes.{runtime_id} names no level mappings"
                )
            parsed[runtime_id] = ("model", "", frozenset(mapping.items()))
            continue
        if mechanism not in ("flag", "config"):
            raise PreferencesError(
                f"{where}: effort.runtimes.{runtime_id} mechanism must be "
                f"'flag' or 'config', not {mechanism!r}"
            )
        if not _SAFE_ARGUMENT.fullmatch(argument):
            raise PreferencesError(
                f"{where}: effort.runtimes.{runtime_id} argument {argument!r} "
                "is not a plain flag or config key"
            )
        named = tuple(
            _effort_level(level, f"effort.runtimes.{runtime_id}", where)
            for level in levels.split(",")
            if level.strip()
        )
        if not named:
            raise PreferencesError(
                f"{where}: effort.runtimes.{runtime_id} names no levels"
            )
        parsed[runtime_id] = (mechanism, argument, frozenset(named))
    return parsed


def _effort_level(value: Any, key: str, where: str) -> str:
    level = str(value or "").strip().lower()
    if level not in EFFORT_LEVELS:
        raise PreferencesError(
            f"{where}: {key} must be one of {', '.join(EFFORT_LEVELS)}, not {value!r}"
        )
    return level


def _model_id(value: Any, name: str, where: str) -> str:
    try:
        return runtimes.validate_model_id(value)
    except ValueError as exc:
        raise PreferencesError(f"{name}{where}: {exc}") from exc


def _free_value(value: Any, name: str, where: str) -> str:
    """Accept only the enumerated vocabulary `model.free` understands."""
    if not isinstance(value, str) or value not in FREE_MODEL_VALUES:
        raise PreferencesError(
            f"{name}{where} must be one of "
            + ", ".join(repr(item) for item in FREE_MODEL_VALUES)
            + f", not {value!r}"
        )
    return value


# ---------- writing ----------


def _write_atomic(path: Path, document: Mapping[str, Any]) -> None:
    """Replace the file in one step, or leave the old one exactly as it was.

    Same reason Helm's state is written this way: a reader that catches a
    truncated file reads a root with no exclusions, which is a cost limit
    silently switched off for as long as the window lasts.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def apply(current: Preferences, key: str, values: Iterable[str] | None) -> Preferences:
    """Return `current` with one key set to `values`, or unset when None.

    Pure, so the CLI validates the whole result before anything is written and
    a rejected value never lands half-applied on disk.
    """
    listed = None if values is None else [str(item) for item in values]
    if listed is not None and not listed:
        raise PreferencesError(f"{key} needs at least one value; use unset to remove it")
    if listed is not None and not takes_list(key) and len(listed) != 1:
        raise PreferencesError(f"{key} takes exactly one value")
    if listed is None:
        takes_list(key)  # reject an unknown key before pretending to remove it

    document = current.document()
    agent = dict(document.get("agent", {}))
    model = dict(document.get("model", {}))
    families = dict(model.get("runtimes", {}))

    effort_section = dict(document.get("effort", {}))
    review_section = dict(document.get("review", {}))
    effort_runtimes = dict(effort_section.get("runtimes", {}))
    taught_runtime = split_effort_runtimes_key(key)
    if taught_runtime is not None:
        if listed is None:
            effort_runtimes.pop(taught_runtime, None)
        else:
            effort_runtimes[taught_runtime] = listed[0]
        if effort_runtimes:
            effort_section["runtimes"] = effort_runtimes
        else:
            effort_section.pop("runtimes", None)

    priced_model = split_model_prices_key(key)
    family = split_model_runtimes_key(key)
    if priced_model is not None:
        prices = dict(model.get("prices", {}))
        if listed is None:
            prices.pop(priced_model, None)
        else:
            prices[priced_model] = listed[0]
        if prices:
            model["prices"] = prices
        else:
            model.pop("prices", None)
    elif family is not None:
        if listed is None:
            families.pop(family, None)
        else:
            families[family] = sorted(set(listed))
        if families:
            model["runtimes"] = families
        else:
            model.pop("runtimes", None)
    elif key == KEY_AGENT_DEFAULT:
        if listed is None:
            agent.pop("default", None)
        else:
            agent["default"] = listed[0]
    elif key == KEY_AGENT_EXCLUDE:
        if listed is None:
            agent.pop("exclude", None)
        else:
            agent["exclude"] = sorted(set(listed))
    elif key == KEY_MODEL_DEFAULT:
        if listed is None:
            model.pop("default", None)
        else:
            model["default"] = listed[0]
    elif key == KEY_MODEL_EXCLUDE:
        if listed is None:
            model.pop("exclude", None)
        else:
            model["exclude"] = sorted(set(listed))
    elif key == KEY_MODEL_FREE:
        if listed is None:
            model.pop("free", None)
        else:
            model["free"] = listed[0]
    elif key == KEY_CLEANUP_AFTER_MERGE:
        cleanup_section = document.setdefault("cleanup", {})
        if listed is None:
            cleanup_section.pop("after_merge", None)
        else:
            cleanup_section["after_merge"] = listed[0]
    elif key == KEY_EXECUTION_TURNS:
        execution_section = document.setdefault("execution", {})
        if listed is None:
            execution_section.pop("turns", None)
        else:
            execution_section["turns"] = listed[0]
    elif key == KEY_EVIDENCE_STANDARD:
        evidence_section = document.setdefault("evidence", {})
        if listed is None:
            evidence_section.pop("standard", None)
        else:
            evidence_section["standard"] = listed[0]
    elif key == KEY_SKILL_SETS:
        if listed is None:
            document.pop("skills", None)
        else:
            document["skills"] = {"sets": sorted(set(listed))}
    elif key == KEY_ORCA_PROJECTS:
        if listed is None:
            document.pop("orca", None)
        else:
            document["orca"] = {"register_projects": listed}
    elif key == KEY_REVIEW_AGENT:
        if listed is None:
            review_section.pop("agent", None)
        else:
            review_section["agent"] = listed[0]
    elif key == KEY_REVIEW_MODEL:
        if listed is None:
            review_section.pop("model", None)
        else:
            review_section["model"] = listed[0]
    elif key == KEY_REVIEW_SKILL_SET:
        if listed is None:
            review_section.pop("skill_set", None)
        else:
            review_section["skill_set"] = listed[0]
    elif key == KEY_EFFORT_DEFAULT:
        if listed is None:
            effort_section.pop("default", None)
        else:
            effort_section["default"] = listed[0]
    elif taught_runtime is None:
        raise _unknown_key(key)

    document["agent"] = agent
    document["model"] = model
    document["effort"] = effort_section
    document["review"] = review_section
    if not agent:
        document.pop("agent")
    if not model:
        document.pop("model")
    if not effort_section:
        document.pop("effort")
    if not review_section:
        document.pop("review")
    if "evidence" in document and not document["evidence"]:
        document.pop("evidence")
    # Re-validate the whole document: the same path a hand-edited file takes,
    # so the CLI can never write something loading would then refuse.
    return _from_document(document, current.path)


def save(preferences: Preferences) -> Path:
    if preferences.path is None:
        raise PreferencesError(
            "no Helm root is configured, so there is nowhere to store preferences. "
            "Run helm init, or point HELM_PREFERENCES_FILE at a file."
        )
    _write_atomic(preferences.path, preferences.document())
    return preferences.path
