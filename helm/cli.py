"""The small public Helm command-line interface."""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import io
import json
import re
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import watchdog as watchdog_module
from .watchdog import DEFAULT_INTERVAL as WATCHDOG_DEFAULT_INTERVAL
from .values import GRANTABLE_ACTIONS, NO_SKILL_SET, REVIEW_SKILL_SETS, SKILL_SETS, TASK_SHAPES
from .coordinator.tidy import STALE_FOLLOW_UP_DAYS
from .learned import bound_learned_knowledge
from .naming import task_name, ticket_of
from .values import SMART_ZONE_TOKENS, STATUS_LIST_SHOWN, newest
from .core import (
    HEALTHY_WORKER_VERDICTS,
    EFFORT_LEVELS,
    AUTHORITY_ENV,
    DELIVERY_DECISION_KIND,
    BLOCKING_GATE_KINDS,
    COMMANDER_ASK_REASONS,
    GATE_ACTION_KINDS,
    PROTECTED_ACTIONS,
    Coordinator,
    HelmError,
    SafetyError,
    StateStore,
    _private_file,
    _validate_project_id,
    _write_private_text,
    project_glyph,
    worker_environment,
)
from .paths import hold_turns_runner_lock, turn_queue_lock
from . import doctor as doctor_module
from . import evaluation as evaluation_module
from . import models
from . import preferences
from . import runtimes
from .herdr import (
    DEFAULT_WAIT_TIMEOUT,
    HerdrAdapter,
    HerdrUnavailable,
    PanePresence,
    SubprocessHerdrClient,
)


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True)


def _project_label(project: dict[str, Any]) -> str:
    # The text name and stable ID are always present; the coloured glyph and hex
    # value are additional visual cues, never the identity by themselves.  The
    # glyph is a character rather than an escape sequence, so it survives piped
    # output, NO_COLOR, and a Herdr pane, where a background tint does not.
    glyph = project_glyph(project.get("color", ""))
    prefix = f"{glyph} " if glyph else ""
    return f"{prefix}{project['name']} ({project['id']}) {project['color']}"


def _rgb(color: str) -> tuple[int, int, int] | None:
    value = str(color or "").strip().lstrip("#")
    if len(value) != 6:
        return None
    try:
        return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    except ValueError:
        return None


def _color_enabled(stream: Any = None) -> bool:
    """Colour is decoration, so it is dropped whenever it could corrupt output."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("HELM_NO_COLOR"):
        return False
    stream = stream if stream is not None else sys.stdout
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _project_paint(project: dict[str, Any], text: str, *, stream: Any = None) -> str:
    """Tint one line with the project's own colour as its background.

    Several projects report into the same session, so the driver needs to see
    at a glance which one is speaking.  The text still names the project, and
    the colour never carries meaning on its own: identity stays in the label.
    """
    rgb = _rgb(project.get("color", ""))
    if rgb is None or not _color_enabled(stream):
        return text
    red, green, blue = rgb
    # Relative luminance picks a foreground that stays readable on any tint.
    luminance = (0.2126 * red + 0.7152 * green + 0.0722 * blue) / 255
    foreground = "30" if luminance > 0.6 else "97"
    return f"\033[48;2;{red};{green};{blue};{foreground}m{text}\033[0m"


def _print_projects(projects: list[dict[str, Any]]) -> None:
    if not projects:
        print("No projects registered.")
        return
    for project in projects:
        print(
            f"{_project_label(project)}  root={project['root']}  "
            f"delivery={project['delivery_policy']}"
        )


def _print_probe(coordinator: Coordinator) -> None:
    """Say which runtimes can actually answer, without calling any unavailable.

    Kept separate from the availability list on purpose. A probe verdict is
    additional evidence, never a downgrade: a runtime that fails its
    non-interactive probe can still be perfectly usable in the interactive form
    Helm launches into a pane, and saying otherwise hides a working option.
    """
    print("")
    print("Probe (one real call per runtime; a failure here does NOT mean unavailable):")
    for runtime in runtimes.BUILTIN_RUNTIMES:
        verdict = coordinator.probe_runtime(runtime.id)
        detail = f" -- {verdict['detail']}" if verdict.get("detail") else ""
        print(f"  {verdict['verdict']:<12} {runtime.id}{detail}")
        if verdict["verdict"] == "auth":
            print(f"               its credential is rejected; repair it with the tool's own login")
        elif verdict["verdict"] in {"failed", "timeout"}:
            print(f"               non-interactive form only; the pane form may still work")


def _print_agents(coordinator: Coordinator, *, check: bool = False) -> None:
    profiles = coordinator.agent_availability() if check else coordinator.list_agent_profiles()

    def print_herdr_only_integrations() -> None:
        if not check:
            return
        integrations = [
            entry
            for entry in coordinator.herdr_integration_availability()
            if not entry["builtin"] and entry["status"].startswith("current")
        ]
        if not integrations:
            return
        names = ", ".join(
            f"{entry['id']} ({'launchable profile' if entry['helm_launchable'] else 'Herdr-only'})"
            for entry in integrations
        )
        print(f"Herdr integrations not in Helm's built-ins: {names}")

    if not profiles:
        # No profile file is the normal case, not a broken one: list the
        # runtimes a task would actually be delegated to.
        for runtime in coordinator.builtin_runtime_availability():
            marker = ""
            if runtime["detected"]:
                marker = " <- this session"
            elif runtime["default"]:
                marker = " <- root default"
            state = (
                "excluded"
                if runtime["excluded"]
                else "available"
                if runtime["available"]
                else "unavailable"
            )
            herdr = ""
            if runtime.get("herdr_integration"):
                herdr = f", herdr={runtime['herdr_integration']}"
            print(f"{runtime['id']} ({runtime['name']}) [built-in, {state}{herdr}]{marker}")
        print_herdr_only_integrations()
        print("No agent profiles configured; built-in runtimes are listed above.")
        return
    for profile in profiles:
        if check:
            state = "available" if profile["available"] else "unavailable"
            if profile.get("builtin"):
                marker = ""
                if profile.get("detected"):
                    marker = " <- this session"
                elif profile.get("default"):
                    marker = " <- root default"
                if profile.get("excluded"):
                    state = "excluded"
                herdr = ""
                if profile.get("herdr_integration"):
                    herdr = f", herdr={profile['herdr_integration']}"
                print(f"{profile['id']} ({profile['name']}) [built-in, {state}{herdr}]{marker} reason={profile['reason']}")
                continue
            print(
                f"{profile['id']} ({profile['name']}) [{state}] "
                f"capacity={profile['active']}/{profile['capacity']} reason={profile['reason']}"
            )
        else:
            domains = ",".join(profile.get("domains", [])) or "-"
            runtime = profile.get("runtime")
            print(
                f"{profile['id']} ({profile['name']}) domains={domains} "
                f"capacity={profile['capacity']}"
                + (f" runtime={runtime}" if runtime else "")
                + f" source={profile['source']}"
            )
    print_herdr_only_integrations()


def _model_cost(entry: Any) -> str:
    """The only two statements Helm makes about cost."""
    return "free" if entry.free else "unknown"


def _profile_runtime_id(
    profile: dict[str, Any],
    *,
    which: "callable[[str], str | None] | None" = None,
) -> str | None:
    """Name the built-in runtime a profile's catalogue may safely be reused from.

    Two provable cases only -- never a bare basename guess, which would credit
    a profile with a built-in's catalogue merely because some other program on
    `PATH` happens to share its name:

    - a validated `runtime` declaration (`_load_agent_profiles` already
      refused anything that does not name a known built-in), as long as an
      explicit command does not name a different program; a declared runtime
      whose command disagrees is a misconfiguration, not evidence.
    - an undeclared command whose executable resolves, through the same
      search Helm would use to launch it, to the exact same file on disk as
      the built-in of that basename -- so `/opt/vendor/pi` is credited only
      when it *is* the `pi` Helm would launch, never merely named `pi`.

    The profile's command is never executed to answer this question.
    """
    find = shutil.which if which is None else which
    declared = profile.get("runtime")
    command = profile.get("command") or []
    basename = Path(str(command[0])).name if command else None
    if declared:
        if basename and basename != declared:
            return None
        return str(declared)
    if basename is None or runtimes.builtin_runtime(basename) is None:
        return None
    profile_resolved = find(command[0])
    builtin_resolved = find(basename)
    if profile_resolved is None or builtin_resolved is None:
        return None
    if profile_resolved != builtin_resolved:
        return None
    return basename


def _agent_models_report(coordinator: Coordinator) -> dict[str, Any]:
    """One deterministic report: readiness per runtime plus live catalogues.

    Catalogue queries run only for runtimes that are launchable *and* not
    excluded by this root -- an excluded runtime's catalogue is not queried,
    because its whole catalogue is unusable with it. `claude`, `codex` and
    `omp` publish no safe catalogue command and are reported unsupported
    rather than guessed at.
    """
    readiness = coordinator.builtin_runtime_availability()
    preference = coordinator.preferences().free_model
    queried: dict[str, Any] = {}
    for entry in readiness:
        if entry["available"] and not entry["excluded"]:
            queried[entry["id"]] = models.query_catalogue(entry["id"])
    runtimes_report = []
    by_id = {entry["id"]: entry for entry in readiness}
    for entry in readiness:
        query = queried.get(entry["id"])
        if query is not None:
            catalogue = {
                "command": list(query.command),
                "supported": query.supported,
                "available": query.available,
                "reason": query.reason,
                "models": [
                    {"id": model.id, "cost": _model_cost(model)}
                    for model in query.models
                ],
            }
        elif not by_id[entry["id"]]["available"]:
            catalogue = {
                "command": [],
                "supported": models.catalogue_command(entry["id"]) is not None,
                "available": False,
                "reason": entry["reason"],
                "models": [],
            }
        else:
            # entry["excluded"] is the only remaining case: every launchable,
            # non-excluded runtime was already queried above.
            catalogue = {
                "command": list(models.catalogue_command(entry["id"]) or ()),
                "supported": models.catalogue_command(entry["id"]) is not None,
                "available": False,
                "reason": "skipped: this root excludes the runtime",
                "models": [],
            }
        runtimes_report.append({
            "id": entry["id"],
            "name": entry["name"],
            "builtin": True,
            "launchable": entry["available"],
            "excluded": entry["excluded"],
            "default": entry["default"],
            "default_reason": entry["default_reason"],
            "detected": entry["detected"],
            "catalogue": catalogue,
        })
    # Same resolved id `builtin_runtime_availability` used above for the
    # built-in rows' own `default` flag, reused here so a profile can be
    # named as the root default too (e.g. `HELM_AGENT=<profile id>`).
    default_agent_id, default_agent_reason = coordinator._root_agent_default()
    excluded_agents = coordinator.excluded_agents()
    for profile in coordinator.list_agent_profiles():
        # A profile's command is never executed here. `_profile_runtime_id`
        # names the built-in runtime only for the two provable cases; anything
        # else (an opaque wrapper, a disagreeing command, no command at all)
        # is reported unsupported rather than guessed at.
        runtime_id = _profile_runtime_id(profile)
        command = profile.get("command") or []
        if runtime_id is not None and runtime_id in excluded_agents:
            # A profile that inherits an excluded runtime is refused the same
            # way a bare `--agent <that runtime>` would be: the root's cost
            # decision, not this command's own shape, is why it has no
            # catalogue -- so it reads exactly like the built-in's own row.
            catalogue = {
                "command": list(models.catalogue_command(runtime_id) or ()),
                "supported": models.catalogue_command(runtime_id) is not None,
                "available": False,
                "reason": "skipped: this root excludes the runtime",
                "models": [],
            }
        else:
            query = queried.get(runtime_id) if runtime_id else None
            if query is not None:
                catalogue = {
                    "command": list(query.command),
                    "supported": query.supported,
                    "available": query.available,
                    "reason": query.reason,
                    "models": [
                        {"id": model.id, "cost": _model_cost(model)}
                        for model in query.models
                    ],
                }
            else:
                catalogue = {
                    "command": [],
                    "supported": False,
                    "available": False,
                    "reason": (
                        f"configured command does not provably invoke a built-in "
                        f"runtime's catalogue command: {' '.join(command) or '(none)'}"
                    ),
                    "models": [],
                }
        runtimes_report.append({
            "id": profile["id"],
            "name": profile["name"],
            "builtin": False,
            "launchable": None,
            "excluded": runtime_id is not None and runtime_id in excluded_agents,
            "default": profile["id"] == default_agent_id,
            "default_reason": default_agent_reason if profile["id"] == default_agent_id else "",
            "detected": False,
            "catalogue": catalogue,
        })
    free_evidence = [
        {"id": model["id"], "runtime": entry["id"]}
        for entry in runtimes_report
        for model in entry["catalogue"]["models"]
        if model["cost"] == "free"
    ]
    return {
        "schema_version": 1,
        "preference": (
            {"key": preferences.KEY_MODEL_FREE, "value": preference}
            if preference
            else None
        ),
        "decision_order": list(coordinator.MODEL_SELECTION_ORDER),
        "rules": list(coordinator.MODEL_SELECTION_RULES),
        "runtimes": runtimes_report,
        "free_evidence": free_evidence,
        "note": (
            "Cost is classified only from an explicit free marker in the "
            "catalogue id; every other model is unknown. Helm reads no "
            "credential store and reports no prices."
        ),
    }


def _print_agent_models(coordinator: Coordinator, *, as_json: bool) -> None:
    report = _agent_models_report(coordinator)
    if as_json:
        print(json.dumps(report, sort_keys=True))
        return
    if report["preference"]:
        print(
            f"preference: {report['preference']['key']} = "
            f"{report['preference']['value']}"
        )
    else:
        print("preference: none (no free-model preference set)")
    print("decision order: " + " > ".join(report["decision_order"]))
    print()
    print(f"{'runtime':<10} {'catalogue':<20} {'status':<12} {'models':<7} {'free'}")
    for entry in report["runtimes"]:
        catalogue = entry["catalogue"]
        command = " ".join(catalogue["command"]) if catalogue["command"] else "(none)"
        if not catalogue["supported"]:
            status = "unsupported"
        elif entry["builtin"] and not entry["launchable"]:
            status = "unavailable"
        elif catalogue["available"]:
            status = "ok"
        else:
            status = "unavailable"
        # `default` fires for HELM_AGENT, the root preference, *and*
        # detection (see `Coordinator._root_agent_default`), but only the
        # first two are a standing choice worth calling "root default" --
        # detection is a guess made for lack of one, the same fact `[this
        # session]` already names for the built-in `detected` flag.
        detected_default = entry["default"] and entry["default_reason"].startswith(
            "same runtime as this Helm session"
        )
        marks = ""
        if entry["excluded"]:
            marks = " [excluded by root]"
        elif entry["default"] and not detected_default:
            marks = " [root default]"
        elif entry["detected"] or detected_default:
            marks = " [this session]"
        print(
            f"{entry['id']:<10} {command:<20} {status:<12} "
            f"{len(catalogue['models']):<7} "
            f"{sum(1 for m in catalogue['models'] if m['cost'] == 'free')}"
            f"{marks}"
        )
        if status != "ok":
            print(f"    reason: {catalogue['reason']}")
    if report["free_evidence"]:
        print()
        print("free (explicit catalogue evidence only):")
        for entry in report["free_evidence"]:
            print(f"  {entry['id']}  ({entry['runtime']})")
    else:
        print()
        print("no explicitly-free models reported by any launchable catalogue")
    print()
    print(report["note"])


def _open_pull_request(
    coordinator: Coordinator, task_id: str, pushed: dict[str, Any]
) -> None:
    """Create the PR with `gh` when it is installed; otherwise hand over a URL.

    Helm never invents a provider API. If the tool a human already uses for
    pull requests is present, use it; if not, say so and print the link rather
    than pretending the PR exists.
    """
    outcome = coordinator.task_outcome(task_id)
    title = outcome["brief"].strip().splitlines()[0][:72]
    body = f"Helm task {task_id} on branch {pushed['branch']}.\n\n{outcome['brief'][:1500]}"
    if shutil.which("gh") is None:
        print("  gh is not installed; open the PR from:")
        print(f"    {pushed['remote_url']}  ({pushed['branch']} -> {pushed['base_branch']})")
        return
    result = subprocess.run(
        [
            "gh", "pr", "create",
            "--head", pushed["branch"],
            "--base", pushed["base_branch"],
            "--title", title,
            "--body", body,
        ],
        cwd=str(Path(coordinator.store.load()["projects"][outcome["project_id"]]["root"])),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    output = result.stdout.strip()
    print(f"  {output or 'gh reported no output'}")
    for line in output.splitlines():
        candidate = line.strip()
        if candidate.startswith("http://") or candidate.startswith("https://"):
            try:
                coordinator.record_pr_opened(task_id, candidate, source="gh")
            except HelmError as exc:
                print(f"  PR URL not recorded in Helm: {exc}")
            else:
                print("  Recorded PR open; monitor it with helm task pr-status")
            return


def _sync_pull_request_status(coordinator: Coordinator, task_id: str) -> dict[str, Any]:
    """Read the task's PR with gh and record the observed delivery state."""
    return coordinator.sync_pull_request(task_id)


def _pr_event_lead(
    coordinator: Coordinator,
    event: dict[str, Any],
    *,
    herdr: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    """The task lead that owns this PR's work, appointing one only when there is work.

    The same order `helm route` uses, starting from the task itself: the
    driver the record names for this task (the lead that created it, adopted
    it, or spent its gates on it); else the live lead named for the task's
    ticket. A task with no ticket goes to the project's lead, as an unticketed
    route does. Every candidate is of the task's own project.

    Only then, and only for an event with something to fix on a PR that is
    still open, a new lead is appointed for the ticket with the event as its
    request -- never another ticket's lead. A green check, an approval, a
    merge or a close is news, and news is not worth starting an agent for:
    those come back as `(None, "quiet")`. `(None, "deferred")` is an
    appointment the root's budget has no room for right now -- at most two
    attempts in ten minutes, across every loop that runs a pass, spent before
    the launch so a launch that fails still counts; `(None, "declined")` a
    project that runs without leads.
    """
    data = coordinator.store.load()
    task = data["tasks"][event["task_id"]]
    project_id = task["project_id"]
    driver, how = coordinator.driver_resolution(task["id"], data=data)
    if how == "root":
        return None, "root"
    if driver is not None and how != "project":
        return driver, how
    ticket = ticket_of(task)
    if ticket:
        named = coordinator.driver_named(project_id, ticket, data=data)
        if named is not None:
            return named, "named"
    elif driver is not None:
        return driver, how
    if not event.get("actionable") or task.get("status") != "pr-open":
        return None, "quiet"
    if not coordinator.project_wants_foreman(project_id):
        return None, "declined"
    if not coordinator.reserve_pr_watch_appointment():
        return None, "deferred"
    started = _start_foreman(
        coordinator, project_id, herdr=herdr, request=event["text"], ticket=ticket or None,
    )
    return started["worker"], "appointed"


def _deliver_pr_watch_events(
    coordinator: Coordinator,
    events: list[dict[str, Any]],
    *,
    herdr: bool = True,
) -> list[str]:
    """Hand each PR watch event to its task's lead, the way an answer is handed.

    Each event is claimed under the store lock first, so when two loops run
    a pass at once only one delivers it. Delivery is recorded as an `answer`
    on the lead, written to its inbox, and woken with `answer_worker` --
    under turns that makes the event the prompt its next turn opens with, and
    starts the runner. A lead appointed for the event carries it in its brief
    instead. One event, one lead, one project: an event is never offered to a
    lead of any other project.

    Returns one line per event for whoever ran the pass. Root only: a lead
    running `helm watch` reads its PRs but does not deliver into itself or a
    sibling, and the next root pass delivers what it left queued.
    """
    lines: list[str] = []
    if not events or coordinator.caller_role() != "root":
        return lines
    for queued in events:
        event = coordinator.claim_pr_watch_event(queued["task_id"])
        if event is None:
            continue
        task_id = event["task_id"]
        ids = event["change_ids"]
        project_id = str(event.get("project_id") or "")
        glyph = _glyph_for(coordinator, project_id)
        headline = (event.get("changes") or [""])[0][:100]
        try:
            lead, how = _pr_event_lead(coordinator, event, herdr=herdr)
            if lead is None:
                if how == "deferred":
                    # Queued, and said once per budget window: a pass every
                    # few seconds repeating "still waiting" is noise.
                    if coordinator.mark_pr_watch_event(task_id, ids, result="deferred"):
                        lines.append(
                            f"{glyph} {project_id} PR watch: task {task_id}: {headline} "
                            "[waiting for a lead; Helm appoints at most two in ten minutes]"
                        )
                    continue
                if how == "declined":
                    # The project runs without leads: the commander is the
                    # only reader left for work that needs doing.
                    coordinator.record_situation(
                        project_id,
                        f"PR watch for task {task_id}: {headline} ({event.get('url')}); "
                        "this project has no task lead to act on it",
                        surface=True, task_id=task_id,
                    )
                    outcome = "recorded for the commander"
                elif how == "root":
                    # The root drives this task: the event is its to act on,
                    # and a lead appointed beside it would be a second driver.
                    if event.get("actionable"):
                        coordinator.record_situation(
                            project_id,
                            f"PR watch for task {task_id}: {headline} ({event.get('url')}); "
                            "you drive this task, so it is yours to act on",
                            surface=True, task_id=task_id,
                        )
                    outcome = "the root drives this task; recorded for the commander"
                else:
                    outcome = "no live lead; nothing to fix, so none appointed"
                coordinator.mark_pr_watch_event(task_id, ids, outcome=outcome)
                lines.append(f"{glyph} {project_id} PR watch: task {task_id}: {headline} [{outcome}]")
                continue
            if lead.get("project_id") != project_id:
                raise SafetyError(
                    f"lead {lead.get('id')} is not in project {project_id}; a PR event never crosses projects"
                )
            coordinator.record_worker_message(
                lead["id"], "answer", event["text"],
                payload={"via": "pr-watch", "task_id": task_id, "url": event.get("url")},
            )
            if how == "appointed":
                outcome = "appointed"
            else:
                recorded = coordinator.latest_answer(lead["id"]) or {}
                note = coordinator.leave_inbox_note(
                    lead["id"], event["text"], note_id=recorded.get("id")
                )
                outcome = "unreachable"
                with contextlib.suppress(HelmError, OSError):
                    adapter = HerdrAdapter(coordinator)
                    adapter.answer_worker(lead["id"], event["text"], note=note)
                    outcome = adapter.last_wake_outcome
        except (HelmError, SafetyError, OSError) as exc:
            coordinator.mark_pr_watch_event(task_id, ids, result="failed", outcome=str(exc))
            lines.append(f"{glyph} {project_id} PR watch: task {task_id}: could not reach a lead: {exc}")
            continue
        coordinator.mark_pr_watch_event(task_id, ids, lead_id=lead["id"], outcome=outcome)
        lines.append(
            f"{glyph} {project_id} PR watch: task {task_id} -> "
            f"{'newly appointed ' if how == 'appointed' else ''}task lead "
            f"{_lead_label(coordinator, lead)} [{outcome}]: {headline}"
        )
    return lines


def _pr_watch_pass(coordinator: Coordinator, *, herdr: bool = True) -> tuple[dict[str, Any], list[str]]:
    """One pass of the PR watch: read what is due, deliver what changed."""
    synced = coordinator.sync_open_pull_requests()
    return synced, _deliver_pr_watch_events(coordinator, synced.get("events") or [], herdr=herdr)



_BOARD_CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#16181d;--mut:#5b6270;--line:#e3e6ea}
@media(prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--fg:#e8eaed;--mut:#98a0ae;--line:#252a33}}
*{box-sizing:border-box}body{margin:0;padding:24px;background:var(--bg);color:var(--fg);
font:15px/1.55 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}
h1{font-size:20px;margin:0 0 4px}.sub{color:var(--mut);font-size:13px;margin-bottom:24px}
.proj{margin:0 0 28px}.proj h2{font-size:16px;margin:0 0 10px;display:flex;gap:8px;align-items:center}
.card{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--tone);
border-radius:10px;padding:14px 16px;margin:0 0 10px;overflow:hidden}
.top{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}
.pill{font-size:11px;font-weight:600;padding:2px 8px;border-radius:20px;background:var(--tone);color:#fff}
.id{font:12px ui-monospace,Menlo,monospace;color:var(--mut)}
.brief{margin:8px 0 0;font-weight:600}
.meta{color:var(--mut);font-size:12px;margin-top:4px}
.result{margin-top:10px;font-size:13px;color:var(--mut);white-space:pre-wrap;
max-height:8.5em;overflow:auto}
.arts{margin-top:10px;display:flex;flex-wrap:wrap;gap:8px}
.arts a{font:12px ui-monospace,Menlo,monospace;text-decoration:none;color:inherit;
border:1px solid var(--line);border-radius:6px;padding:3px 8px}
.arts a.gone{opacity:.45;text-decoration:line-through}
video{margin-top:10px;max-width:min(100%,420px);border-radius:8px;display:block}
pre{margin:8px 0 0;font:12px ui-monospace,Menlo,monospace;color:var(--mut);
overflow-x:auto;white-space:pre}
.none{color:var(--mut)}
"""
_TONES = {"green": "#1f9d55", "amber": "#c98a00", "red": "#c9372c", "grey": "#6b7280"}


def _esc(text: Any) -> str:
    return (
        str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def _board_html(projects: list[dict[str, Any]], generated: str) -> str:
    parts = [
        "<!doctype html><meta charset=utf-8><title>Helm board</title>",
        f"<style>{_BOARD_CSS}</style>",
        "<h1>Helm board</h1>",
        f"<div class=sub>Generated {_esc(generated)} \u00b7 what each agent produced, "
        "without merging anything</div>",
    ]
    if not projects:
        parts.append("<p class=none>No tasks yet.</p>")
    for project in projects:
        parts.append(
            f"<section class=proj><h2><span>{_esc(project['glyph'])}</span>"
            f"<span>{_esc(project['name'])}</span>"
            f"<span class=id>{_esc(project['id'])}</span></h2>"
        )
        for task in project["tasks"]:
            tone = _TONES.get(task["tone"], _TONES["grey"])
            parts.append(f"<div class=card style='--tone:{tone}'>")
            parts.append(
                f"<div class=top><span class=pill>{_esc(task['label'])}</span>"
                f"<span class=id>{_esc(task['id'])}</span></div>"
            )
            parts.append(f"<div class=brief>{_esc(task['brief'])}</div>")
            bits = [f"agent {task['agent'] or '-'}", f"domain {task['domain'] or 'none'}"]
            if task.get("branch"):
                bits.append(_esc(task["branch"]))
            joined = " \u00b7 ".join(_esc(b) for b in bits)
            parts.append(f"<div class=meta>{joined}</div>")
            if task["diffstat"]:
                parts.append("<pre>" + _esc(chr(10).join(task["diffstat"])) + "</pre>")
            if task["result"]:
                parts.append(f"<div class=result>{_esc(task['result'])}</div>")
            if task["artifacts"]:
                parts.append("<div class=arts>")
                for art in task["artifacts"]:
                    cls = "" if art["exists"] else " class=gone"
                    parts.append(
                        f"<a{cls} href='file://{_esc(art['abs'])}'>{_esc(art['path'])}</a>"
                    )
                parts.append("</div>")
                for art in task["artifacts"]:
                    if art["exists"] and art["kind"] in {"mp4", "mov", "m4v", "webm"}:
                        parts.append(
                            f"<video controls preload=metadata "
                            f"src='file://{_esc(art['abs'])}'></video>"
                        )
            parts.append("</div>")
        parts.append("</section>")
    return chr(10).join(parts)


def _print_outcome(outcome: dict[str, Any]) -> None:
    print(
        f"{outcome.get('glyph', '')} Task {outcome['task_id']} [{outcome['status']}] "
        f"project={outcome['project_id']} agent={outcome['agent_id']}"
    )
    print(f"  brief: {outcome['brief'][:160]}")
    print(f"  branch: {outcome['branch']} (from {outcome['base_branch']})")
    print(f"  worktree: {outcome['workspace']}{'' if outcome['workspace_exists'] else '  [GONE]'}")
    if outcome["commits"]:
        print("  commits:")
        for line in outcome["commits"]:
            print(f"    {line}")
    if outcome["diffstat"]:
        print("  changes:")
        for line in outcome["diffstat"]:
            print(f"    {line.strip()}")
    if outcome["dirty"]:
        # Uncommitted work is invisible to a merge and to a reviewer.
        print(f"  UNCOMMITTED ({len(outcome['dirty'])} path(s)) - not on the branch:")
        for line in outcome["dirty"][:10]:
            print(f"    {line}")
    if outcome["artifacts"]:
        print("  artifacts:")
        for entry in outcome["artifacts"]:
            where = "project+worktree" if entry["in_project"] and entry["in_worktree"] else (
                "worktree only" if entry["in_worktree"] else
                "project only" if entry["in_project"] else "MISSING"
            )
            print(f"    {entry['path']}  [{where}]")
    for message in outcome["messages"][-4:]:
        print(f"  {message['kind']}: {message['text'][:300]}")
    if outcome["workspace_exists"]:
        print(f"  open it:  cd {outcome['workspace']}")
        # The pinned revision, not the movable branch name: `base_branch`
        # can have advanced since this task was created, and diffing
        # against it would pull in commits nobody on this task wrote --
        # the same defect `task_outcome()` itself already avoids.
        diff_base = outcome.get("base_revision") or outcome["base_branch"]
        print(f"  full diff: git -C {outcome['workspace']} diff {diff_base}...HEAD")


def _print_delivery(delivered: list[dict[str, Any]]) -> None:
    if not delivered:
        print("No build outputs to deliver.")
        return
    for entry in delivered:
        if entry["status"] == "delivered":
            print(f"  delivered {entry['path']}")
        elif entry["status"] == "exists":
            print(f"  SKIPPED {entry['path']} (differs from the project copy; --force to replace)")
        elif entry["status"] == "missing":
            print(f"  MISSING {entry['path']} (recorded but not in the worktree)")


def _liveness_probe(coordinator):
    """A Herdr-aware liveness answer, or None when nothing can tell.

    `worker_health` judges a paneless worker on an idle log file alone, which
    reads a six-minute model call as a stall. Only the Herdr layer can ask the
    provider whether the session is still there, so the caller supplies it and
    core stays provider-neutral. Any failure answers "unknown" rather than
    "dead": an unavailable provider must never look like evidence.
    """
    adapter = None

    def probe(worker):
        nonlocal adapter
        try:
            if adapter is None:
                adapter = HerdrAdapter(coordinator)
            return adapter._provider_worker_alive(worker)
        except Exception:
            return None

    return probe

def _when_label(stamp: str | None = None, seconds: float | None = None) -> str:
    """When it arrived, in local time, beside how long it has been waiting.

    Two different questions, and a reader needs both. The age answers "how long
    have I left this" -- the one that decides whether to act now. The clock time
    answers "when did this reach me", which is what a reader correlates against
    a deploy, a log, or their own memory of what they were doing, and what an
    age alone cannot give back.

    Local time on purpose: the reader is deciding about their own day, not
    reconciling zones. Date included because a bare HH:MM on a nine-day-old
    item reads as this morning.
    """
    moment = None
    if stamp:
        with contextlib.suppress(ValueError):
            moment = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if moment is None and seconds is not None and seconds >= 0:
        moment = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=seconds)
    if moment is None:
        return f"{'':>11} {_age_label(stamp, seconds)}"
    local = moment.astimezone()
    return f"{local:%m-%d %H:%M} {_age_label(stamp, seconds)}"


def _lead_label(coordinator: Coordinator, worker: dict[str, Any] | None) -> str:
    """How a task lead is addressed in a line the commander reads.

    The NAME first, the generated key in brackets behind it. A line opening
    `w-z04ead74c431` has to be resolved before it means anything, and a report
    of six such lines is unreadable in practice -- which is the whole reason
    names exist. The id stays because it is what every other command takes.

    Falls back to the bare id when the record cannot be read: a label is worth
    less than the line it sits in, so nothing here may raise.
    """
    if not worker:
        return ""
    worker_id = str(worker.get("id") or "")
    with contextlib.suppress(HelmError, OSError, KeyError):
        task = coordinator.store.load().get("tasks", {}).get(worker.get("task_id")) or {}
        name = task_name(task, fallback="")
        # `task_name`'s last resort is the task id, which is right for a record
        # and wrong for a label: it puts two opaque keys side by side where a
        # name should be. An unnamed lead is addressed by its worker id alone.
        if name and name not in {worker_id, str(task.get("id") or "")}:
            return f"{name} ({worker_id})"
    return worker_id


def _epoch_of(stamp: str | None) -> float:
    """An ISO timestamp as an epoch float, or 0 when it cannot be read.

    Zero on purpose: a record whose age nobody can establish must not be the
    reason something is called neglected.
    """
    if not stamp:
        return 0.0
    with contextlib.suppress(ValueError):
        return _dt.datetime.fromisoformat(
            str(stamp).replace("Z", "+00:00")
        ).timestamp()
    return 0.0


def _age_seconds(stamp: str | None) -> float:
    """How old an ISO timestamp is, or 0 when it cannot be read.

    Zero for an unreadable stamp on purpose: this gates whether something is
    old enough to complain about, and complaining about a record whose age
    nobody can establish is exactly the false alarm the gate exists to stop.
    """
    if not stamp:
        return 0.0
    with contextlib.suppress(ValueError):
        moment = _dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return _dt.datetime.now(_dt.timezone.utc).timestamp() - moment.timestamp()
    return 0.0


def _age_label(stamp: str | None = None, seconds: float | None = None) -> str:
    """How long this has been waiting, compactly, for the front of a line.

    Relative rather than absolute on purpose: the question a reader is asking
    is "has this been ignored, or did it just happen", and "6d" answers it
    where "2026-08-11 04:12" makes them do arithmetic first. Without it every
    item reads as equally urgent -- a blocker from six days ago and one from
    this minute look identical -- which is the same failure as an attention
    list full of healthy workers, wearing different clothes.

    It goes in the DISPLAY string only, never in the identity `--changes`
    compares on. An age ticks on every poll, so keying on it would make every
    unchanged line look new forever.
    """
    if seconds is None and stamp:
        with contextlib.suppress(ValueError):
            moment = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            seconds = _dt.datetime.now(_dt.timezone.utc).timestamp() - moment.timestamp()
    if seconds is None or seconds < 0:
        return "   ?"
    if seconds < 90:
        return f"{int(seconds):>3}s"
    if seconds < 5400:
        return f"{int(seconds // 60):>3}m"
    if seconds < 172800:
        return f"{int(seconds // 3600):>3}h"
    return f"{int(seconds // 86400):>3}d"

def _glyph_for(coordinator: Coordinator, project_id: str) -> str:
    """A project's colour glyph, so any report says which project it is about.

    A line about one project among several is ambiguous without it, and colour
    is the fastest thing a human reads.
    """
    for project in coordinator.list_projects():
        if project["id"] == project_id:
            return project_glyph(project.get("color", ""))
    return ""


def _print_project_status(status: dict[str, Any], *, show_all: bool = False) -> None:
    p = status["project"]
    print(f"{p['glyph']} {p['name']} ({p['id']})")
    counts = " ".join(f"{k}={v}" for k, v in status["counts"].items())
    print(f"  tasks: {counts or 'none'}")

    def section(title: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Every list here grows with the project's age; the newest few are
        # what a reader acts on, and the count says the rest exists.
        shown, hidden = newest(entries, None if show_all else STATUS_LIST_SHOWN)
        if entries:
            print(f"  {title}:")
        if hidden:
            print(f"    ({hidden} older not shown: helm project status {p['id']} --all)")
        return shown

    # Routed requests come above the action items: an unanswered one is the
    # one thing here a foreman is supposed to be acting on right now.
    for entry in section("routed requests awaiting the task lead", status.get("pending_requests") or []):
        first = (entry["text"].strip().splitlines() or [""])[0][:120]
        print(f"    {entry['at'][:10]} {first} (task={entry['task_id']})")
    # A decision waiting on the commander is never the part that gets cut,
    # and the oldest one is the one waiting longest; only follow-ups are capped.
    decisions = [e for e in status["action_items"] if e.get("kind") in GATE_ACTION_KINDS]
    follow_ups = [e for e in status["action_items"] if e.get("kind") not in GATE_ACTION_KINDS]
    shown_items = decisions + newest(follow_ups, None if show_all else STATUS_LIST_SHOWN)[0]
    if shown_items:
        print("  action items:")
    if len(decisions) + len(follow_ups) > len(shown_items):
        print(
            f"    ({len(decisions) + len(follow_ups) - len(shown_items)} older follow-ups "
            f"not shown: helm project status {p['id']} --all)"
        )
    for entry in shown_items:
        task = f" task={entry['task_id']}" if entry.get("task_id") else ""
        gate = " [decision]" if entry.get("kind") in GATE_ACTION_KINDS else ""
        print(
            f"    {entry['at'][:10]}{gate} {entry['text']} "
            f"({entry['source']}{task})"
        )
    for entry in section("situation", status["situation"]):
        print(f"    {entry['at'][:10]} {entry['text']}")
    for entry in section(
        "typed into a worker's session (steering, never an approval)", status.get("feedback") or []
    ):
        who = "you (accepted)" if entry.get("author") == "commander" else "unverified"
        first = (entry["text"].strip().splitlines() or [""])[0][:100]
        print(
            f"    {entry['at'][:10]} {entry['id']} [{who}] {first} "
            f"(task={entry.get('task_id')} tip={str(entry.get('tip') or '')[:10]})"
        )
    for entry in section("unmerged", status["unmerged"]):
        print(f"    [{entry['status']}] {entry['task_id']} {entry['brief']}")
    for entry in section("needs attention", status["needs_attention"]):
        print(f"    {entry['worker_id']} [{entry['verdict']}] {entry['detail']}")
    for entry in section("unresolved failures (evidence kept)", status["evidence"]):
        signature = entry["signatures"][-1] if entry["signatures"] else "no signature"
        print(f"    {entry['task_id']} [{entry['task_status']}] {signature[:90]}")
    if status["grants"]:
        print(f"  standing approvals: {len(status['grants'])}")
    if status["history_entries"]:
        print(f"  ({status['history_entries']} older situation entries rolled to history)")


def _print_approval_grants(coordinator: Coordinator, *, include_revoked: bool = False) -> None:
    grants = coordinator.list_approval_grants(include_revoked=include_revoked)
    if not grants:
        print("No standing approvals; every protected action waits for your word, commander.")
        return
    for grant in grants:
        state = "revoked" if grant.get("revoked_at") else "live"
        scope = grant["project_id"] or "all projects"
        stale = f" (stale after {grant['stale_days']} days)" if grant.get("stale_days") else ""
        print(
            f"{grant['id']} [{state}] {grant['action']} for {scope}{stale} "
            f"granted_by={grant['granted_by']}: {grant['note']}"
        )


#: Update lines that restate a decision this view already prints in full.
#: Echoing them above the real thing is not extra safety -- it pushes the
#: one genuinely new line (a foreman's report) off the top of the screen
#: behind twelve copies of a decision that is listed below anyway.
_DECISION_UPDATE_PREFIXES = ("DECISION REQUIRED:", "ACTION REQUIRED:")


def _print_new_project_updates(
    coordinator: Coordinator,
    project_id: str | None,
    *,
    heading: str,
    skip_decisions: bool = False,
) -> None:
    """Surface foreman/worker pushes the root has not been shown yet.

    A push lands in the durable record and stops there: nothing carries it
    into the root's own session, so it reached the commander only if the
    coordinator happened to re-read the project. That made relaying a
    finished investigation depend on the coordinator remembering to look,
    which is the same failure mode as every other rule that lives only in
    prose -- and it fails silently, because an unread report and a project
    with nothing to say are indistinguishable from the root.

    So every root command that touches a project says what arrived since it
    last looked. Marking them seen here is deliberate and matches `watch`:
    they have now been shown to the root, and repeating them forever would
    train the reader to skip exactly the lines that matter.
    """
    with contextlib.suppress(HelmError, OSError):
        # Marking happens for everything fetched, including what is filtered
        # out below: a decision suppressed here is still being shown to the
        # root, in full, by the caller's own action-item list.
        updates = coordinator.project_updates_for_watch(project_id)
        lines = []
        for update in updates:
            glyph = f"{update['glyph']} " if update.get("glyph") else ""
            first = next(
                (
                    line.strip()
                    for line in str(update.get("text", "")).splitlines()
                    if line.strip()
                ),
                "",
            )
            if skip_decisions and first.startswith(_DECISION_UPDATE_PREFIXES):
                continue
            lines.append(f"  {glyph}{update['project_id']}: {first[:220]}")
        if not lines:
            return
        print(heading)
        for line in lines:
            print(line)
        print()


def _print_status(coordinator: Coordinator, project_id: str | None) -> None:
    report = coordinator.status(project_id)
    # Before anything Helm is doing: what a foreman or worker said that the
    # root has not seen. A completed investigation nobody relayed is worse
    # than a noisy line, because it looks like silence.
    _print_new_project_updates(
        coordinator,
        project_id,
        heading="New since you last looked:",
        skip_decisions=True,
    )
    # First, because it is the only part nobody else can act on. Everything
    # below is what Helm is doing; this is what it is waiting on a human for.
    escalations = coordinator.open_escalations(project_id)
    # Released and delivered: the worker's move, not an ask of the commander.
    authorized = [item for item in escalations if item.get("authorized_at")]
    escalations = [item for item in escalations if not item.get("authorized_at")]
    if escalations:
        print(f"Needs you ({len(escalations)}):")
        for item in escalations:
            glyph = _glyph_for(coordinator, item["project_id"]) if item["project_id"] else " "
            first = next(
                (line.strip() for line in item["text"].splitlines() if line.strip()), ""
            )
            # A diagnostic entry could not be checked against a live record --
            # its worker or task is missing -- so the line says that plainly
            # rather than presenting it as an ordinary, verified escalation.
            mark = " [UNVERIFIED: worker or task record missing]" if item.get("diagnostic") else ""
            print(
                f"  {glyph} {item['kind']:15} {item['role']:8} {item['worker_id']}  "
                f"{first[:88]}{mark}"
            )
        print()
    if authorized:
        print(f"Already authorized, waiting on the worker ({len(authorized)}):")
        for item in authorized:
            glyph = _glyph_for(coordinator, item["project_id"]) if item["project_id"] else " "
            print(
                f"  {glyph} task {item['task_id']}: waiting on worker {item['worker_id']} "
                f"since {_age_label(item['authorized_at']).strip()}"
            )
        print()
    # A worker result nobody merged is not an escalation -- no agent is stuck
    # on it -- so it never reached this view, and a fresh coordinator saw a
    # quiet project instead of a change waiting on a decision.
    pending = coordinator.open_action_items(project_id)
    # A confirmation gate is not a follow-up: a foreman is stopped behind it and
    # can launch nothing until it is answered. Printed among the delivery and
    # cleanup decisions it sorted level with branches nobody has swept in a
    # week, and a list that long is one the reader learns to skip -- which is
    # how a gate blocking live work sat unanswered while the project looked
    # merely quiet. It goes beside the escalations, which is the section that
    # means "nothing moves until you answer".
    blocking = [i for i in pending if i.get("kind") in BLOCKING_GATE_KINDS]
    pending = [i for i in pending if i.get("kind") not in BLOCKING_GATE_KINDS]
    if blocking:
        print(f"Waiting on your decision ({len(blocking)}):")
        for item in blocking:
            task = f" task={item['task_id']}" if item.get("task_id") else ""
            print(
                f"  {item['glyph']} {item['project_id']} GATE{task}: "
                f"{item['text'][:110]}"
            )
        print()
    if pending:
        # Delivery gates first: a follow-up is somebody's note about later, and
        # a gate is work sitting still until it is answered.
        ordered = sorted(
            pending, key=lambda i: i.get("kind") not in GATE_ACTION_KINDS
        )
        print(f"Decisions and follow-ups ({len(pending)}):")
        for item in ordered:
            task = f" task={item['task_id']}" if item.get("task_id") else ""
            label = "decision" if item.get("kind") in GATE_ACTION_KINDS else "action"
            print(
                f"  {item['glyph']} {item['project_id']} {label}{task}: "
                f"{item['text'][:110]}"
            )
        print()
    if report["projects"]:
        print("Projects:")
        _print_projects(report["projects"])
    else:
        print("Projects: none")
    print("Tasks:")
    if not report["tasks"]:
        print("  none")
    else:
        projects = {project["id"]: project for project in report["projects"]}
        # When filtered data is not requested, status() contains all projects.
        if not projects:
            projects = {project["id"]: project for project in coordinator.list_projects()}
        for task in report["tasks"]:
            project = projects.get(task["project_id"], {"name": "?", "id": task["project_id"], "color": "?"})
            print(
                f"  [{task['status']}] {_project_label(project)} task={task['id']} "
                f"brief={task['brief']} policy={task['delivery_policy']}"
            )
            if task.get("blocked_by"):
                print(f"    blocked by {', '.join(task['blocked_by'])}")
            if task.get("workspace"):
                print(f"    workspace={task['workspace']}")
            if task.get("domain"):
                print(f"    domain={task['domain']} ({task.get('domain_selection', 'selected')})")
            if task.get("agent_id"):
                print(f"    agent={task['agent_id']} reason={task.get('agent_reason', '')}")
    # The whole point of delegation is that nobody watches the panes, so the
    # default view has to say when a worker has gone quiet.
    needs_attention = [
        entry
        for entry in coordinator.worker_health(liveness=_liveness_probe(coordinator))
        # Same healthy set as `watch`, `driving` included for the same reason:
        # a foreman waiting on a worker it launched is working, and listing it
        # as needing attention is how a real stall stops standing out.
        if entry["verdict"] not in HEALTHY_WORKER_VERDICTS
        and (project_id is None or entry["project_id"] == project_id)
    ]
    if needs_attention:
        print("Needs attention:")
        for entry in needs_attention:
            print(
                f"  {entry['worker_id']} [{entry['verdict']}] task={entry['task_id']} "
                f"agent={entry['agent_id']}: {entry['detail']}"
            )
        print("  run: helm watch --nudge")
    # A standing approval acts without anyone being asked, so it is shown
    # every time rather than living only in the command that created it.
    live_grants = coordinator.list_approval_grants()
    if live_grants:
        print("Standing approvals:")
        for grant in live_grants:
            scope = grant["project_id"] or "all projects"
            print(f"  {grant['id']} {grant['action']} for {scope}: {grant['note']}")
    print("Recent messages:")
    if not report["messages"]:
        print("  none")
    else:
        projects = {project["id"]: project for project in coordinator.list_projects()}
        for message in report["messages"]:
            project = projects.get(
                message["project_id"],
                {"name": "?", "id": message["project_id"], "color": "?"},
            )
            status = f" status={message['status']}" if message.get("status") else ""
            line = (
                f"  [{_project_label(project)}] task={message.get('task_id') or '-'} "
                f"{message['kind']}{status}: {message['text']}"
            )
            print(_project_paint(project, line))


def _release_finished_space(coordinator: Coordinator, task: dict[str, Any]) -> None:
    """Close a project's space if this transition left it with nothing pending."""
    # A foreman never stopped on its own, and a running worker blocks the
    # release below -- so the space could never be freed while the project had
    # a driver, which is every project by default. Let it finish first.
    with contextlib.suppress(HelmError, SafetyError, OSError):
        stood_down = coordinator.stand_down_idle_foreman(task["project_id"])
        if stood_down:
            print(
                f"{_glyph_for(coordinator, task['project_id'])} {task['project_id']} "
                f"task lead {stood_down['id']} stood down; nothing left to drive"
            )
    # A task transition such as merge/deliver is when Helm knows the result has
    # been acted on. Release the settled tabs before deciding whether the whole
    # space is idle; otherwise those old panes make a finished project look
    # active and hide the result from the next coordinator.
    with contextlib.suppress(HelmError, OSError):
        released_tabs = HerdrAdapter(coordinator).release_finished_tabs()
        if released_tabs:
            print(f"Closed {len(released_tabs)} finished worker tab(s)")
    released = False
    with contextlib.suppress(HelmError, OSError):
        released = HerdrAdapter(coordinator).close_project_space_if_finished(task["project_id"])
    if released:
        print(f"Closed the Herdr space for project {task['project_id']}")


def _print_learning(proposal: dict[str, Any]) -> None:
    print(
        f"{proposal['id']} [{proposal['status']}] domain={proposal['domain_id']} "
        f"confidence={proposal['confidence']}: {proposal['proposed_fact']}"
    )
    if proposal.get("conflicts"):
        print(f"  conflicts: {_json(proposal['conflicts'])}")
    print(f"  source task: {proposal['source_task_id']}")
    print(f"  rationale: {proposal['rationale']}")


_SAFE_DOMAIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _print_tidy(tidied: dict[str, Any]) -> None:
    verb = "would close" if tidied.get("dry_run") else "closed"
    resolved = tidied["resolved"]
    print(f"{verb} {len(resolved)} decision(s); {tidied['kept']} still open")
    by_project: dict[str, list[dict[str, Any]]] = {}
    for entry in resolved:
        by_project.setdefault(entry["project_id"], []).append(entry)
    for project_id, entries in sorted(by_project.items()):
        kinds: dict[str, int] = {}
        for entry in entries:
            kinds[str(entry.get("kind"))] = kinds.get(str(entry.get("kind")), 0) + 1
        print(f"  {project_id}: " + ", ".join(f"{count} {kind}" for kind, count in sorted(kinds.items())))
    stale = tidied.get("for_your_eye") or []
    if stale:
        print(
            f"For your eye, commander: {len(stale)} follow-up(s) older than "
            f"{STALE_FOLLOW_UP_DAYS} days. Helm cannot tell whether a caveat was dealt with; "
            "close each with `helm project resolve <project> <item> --note \"...\"`:"
        )
        for entry in stale:
            task = f" task={entry['task_id']}" if entry.get("task_id") else ""
            print(f"  {entry['project_id']} {entry['id']} {entry['age_days']}d{task}: {entry['text']}")


def _peak_cell(peak: Any) -> str:
    """Thousands of tokens, with a marker past the smart zone."""
    tokens = int(peak or 0)
    if not tokens:
        return ""
    return f"{tokens // 1000}k" + ("!" if tokens > SMART_ZONE_TOKENS else "")


def _print_ledger(report: dict[str, Any]) -> None:
    rows = report["rows"]
    scope = f" for {report['project_id']}" if report.get("project_id") else ""
    print(f"Ledger, last {report['days']:g} day(s){scope}: {len(rows)} worker task(s)")
    if not rows:
        return
    print("| task | project | ticket | shape | status | to result | reviews | catches | asks | turns | ctx KB | peak ctx | out tokens | cost |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for row in rows:
        cost = f"${row['cost_usd']:.2f}" if isinstance(row.get("cost_usd"), (int, float)) else ""
        minutes = f"{row['minutes_to_result']:g}m" if isinstance(row.get("minutes_to_result"), (int, float)) else ""
        print(
            f"| {row['task_id']} | {row['project_id']} | {row.get('ticket') or ''} | {row['shape']} | "
            f"{row['delivery']}{' (archived)' if row['archived'] else ''} | {minutes} | {row['review_rounds']} | "
            f"{row['review_catches']} | {row['questions'] + row['blockers'] + row['approvals']} | {row['turns']} | "
            f"{row['context_kb'] if row.get('context_kb') is not None else ''} | "
            f"{_peak_cell(row.get('peak_context'))} | "
            f"{row['output_tokens']} | {cost} |"
        )
    totals = report["totals"]
    median = f"{totals['median_minutes_to_result']:g}m" if totals.get("median_minutes_to_result") is not None else "n/a"
    cost = (
        f"${totals['cost_usd']:.2f} (known for {totals['cost_known_for']} of {totals['tasks']}"
        + (f", {totals['priced_for']} priced from model.prices" if totals.get("priced_for") else "")
        + ")"
        if totals.get("cost_usd") is not None
        else "not known (set model.prices.<model> to price transcripts)"
    )
    if totals.get("past_smart_zone"):
        print(
            f"{totals['past_smart_zone']} task(s) ran a session past {SMART_ZONE_TOKENS // 1000}k tokens of context "
            "(marked !): judgement generally falls off there; slice the work smaller or clear the session."
        )
    print(
        f"totals: {totals['delivered']} delivered, {totals['failed']} failed, median time to result {median}, "
        f"{totals['review_rounds']} review round(s) with {totals['review_catches']} catch(es) "
        f"({totals.get('learning_not_followed', 0)} restating applied knowledge), "
        f"{totals['questions']} question(s), {totals['approvals']} approval(s), "
        f"{totals['output_tokens']} output tokens, cost {cost}"
    )


def _print_inspect(report: dict[str, Any]) -> None:
    task = report["task"]
    project = report["project"]
    print(
        _project_paint(
            project, f"Task {task['id']} [{task['status']}] project={_project_label(project)}"
        )
    )
    print(f"  brief: {task['brief']}")
    if task.get("brief_truncated"):
        cut = task["brief_truncated"]
        print(
            f"  BRIEF TRUNCATED: {cut.get('chars')} characters cut to {cut.get('limit')}; "
            + (
                f"the whole brief is at {cut['path']}"
                if cut.get("path")
                else "the agent never saw the rest"
            )
        )
    if task.get("shape"):
        print(
            f"  shape: {task['shape']}"
            + (f" -- {task['shape_reason']}" if task.get("shape_reason") else "")
        )
        check = task.get("shape_check") or {}
        for finding in check.get("findings") or []:
            print(f"    shape check: {finding}")
    if task.get("skill_set"):
        method = task.get("working_method") or {}
        print(f"  skill set: {task['skill_set']}" + (f" -- {method['note']}" if method.get("note") else ""))
    print(f"  policy: {task['delivery_policy']}")
    if task.get("blocked_by"):
        print(f"  blocked by: {', '.join(task['blocked_by'])} (launches once every one is delivered)")
    if task.get("context_bytes"):
        indexed = task.get("context_indexed") or []
        print(
            f"  context: {task['context_bytes'] / 1000:.0f} KB handed to the worker"
            + (f"; indexed rather than in full: {', '.join(indexed)}" if indexed else "")
        )
    print(f"  branch: {task['branch']}")
    print(f"  workspace: {task['workspace']}")
    # What this task will actually be RUN as. Absent from inspect until a
    # foreman was asked to verify an effort it had passed and found the
    # command's own record unreadable -- a setting nobody can inspect is a
    # setting nobody can check was honoured.
    chosen = [
        (label, task.get(key))
        for label, key in (
            ("agent", "agent_override"),
            ("model", "model"),
            ("effort", "effort"),
        )
        if task.get(key)
    ]
    if chosen:
        print("  " + "  ".join(f"{label}: {value}" for label, value in chosen))
    if task.get("effort_reason"):
        print(f"  effort chosen because: {task['effort_reason']}")
    if task.get("domain"):
        print(f"  domain: {task['domain']} ({task.get('domain_selection', 'selected')})")
    if task.get("agent_id"):
        print(f"  agent: {task['agent_id']} ({task.get('agent_reason', '')})")
    if task.get("approval"):
        print(f"  approval: {_json(task['approval'])}")
    if task.get("read_only"):
        print("  read-only: exempt from the requirement/solution gates")
    if task.get("gate_waiver"):
        waiver = task["gate_waiver"]
        print(
            f"  gates skipped: created by {'the root' if waiver.get('by') == 'root' else 'lead ' + str(waiver.get('by'))} "
            f"shaped {waiver.get('shape')} at {waiver.get('at')}; a re-shape away from small makes the pair owed before delivery"
            + (f" (voided: re-shaped {waiver.get('voided_by_shape')} at {waiver.get('voided_at')})" if waiver.get("voided_at") else "")
        )
    gates = task.get("gates") or {}
    if any(gates.values()):
        print("  gates:")
        for gate_type in ("requirement", "solution"):
            gate = gates.get(gate_type)
            if gate is None:
                print(f"    {gate_type}: not proposed")
            elif gate.get("skipped"):
                print(f"    {gate_type}: skipped -- {gate['text']}")
            elif gate.get("confirmed_at"):
                print(f"    {gate_type}: confirmed at {gate['confirmed_at']} -- {gate['text']}")
            else:
                print(f"    {gate_type}: proposed, waiting on the commander -- {gate['text']}")
        if gates.get("bound_task_id"):
            print(
                f"    confirmed pair already authorized task {gates['bound_task_id']}; "
                "propose and reconfirm a gate to authorize another"
            )
    if report["workers"]:
        print("Workers:")
        for worker in report["workers"]:
            print(
                f"  {worker['id']} [{worker['status']}] pid={worker.get('pid')} "
                f"agent={worker.get('agent_id', 'default')} reason={worker.get('agent_reason', '')} "
                f"command={worker['command']}"
            )
    print("Messages:")
    if not report["messages"]:
        print("  none")
    for message in report["messages"]:
        # Same tint as the task header, so a message read out of context is
        # still attributable to its project at a glance.
        print(_project_paint(project, f"  {message['kind']}: {message['text']}"))
    if report["artifacts"]:
        print("Artifacts:")
        for artifact in report["artifacts"]:
            print(f"  {artifact['path']} ({artifact['kind']})")


def _root_argument(args: argparse.Namespace) -> Path | None:
    if args.command == "init":
        configured = os.environ.get("HELM_ROOT")
        requested = args.helm_root or args.init_root_option
        if requested is None and args.init_root != ".":
            requested = args.init_root
        return Path(requested or configured or ".").expanduser().resolve()
    if args.helm_root or getattr(args, "run_root_option", None):
        return Path(args.helm_root or args.run_root_option).expanduser().resolve()
    configured = os.environ.get("HELM_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    state_dir = args.state_dir or os.environ.get("HELM_STATE_DIR")
    if state_dir and Path(state_dir).expanduser().name == "state":
        return Path(state_dir).expanduser().resolve().parent
    current = Path.cwd().resolve()
    if args.command == "run" or (current / "projects").is_dir() or (current / "state").is_dir():
        return current
    return None


def _store_for_args(args: argparse.Namespace) -> tuple[StateStore, Path | None]:
    root = _root_argument(args)
    if args.command == "init" and root is not None:
        return StateStore(root / "state", helm_root=root), root
    # Opening a store normally repairs the permissions of the directory and
    # files it finds. That is right for a command about to write and wrong for
    # `doctor`, whose entire contract is that it changes nothing -- and the
    # store is opened here, before dispatch, so the repair would already have
    # happened by the time doctor looked. A read-only store performs no repair
    # and refuses every write.
    read_only = args.command == "doctor"
    state_dir = args.state_dir or os.environ.get("HELM_STATE_DIR")
    if state_dir:
        store = StateStore(state_dir, helm_root=root, read_only=read_only)
    elif root is not None:
        store = StateStore(root / "state", helm_root=root, read_only=read_only)
    else:
        store = StateStore(read_only=read_only)
    return store, root or store.configured_root()


def _discover_if_configured(coordinator: Coordinator, helm_root: Path | None) -> None:
    if helm_root is not None and (helm_root / "projects").is_dir():
        coordinator.discover_projects(helm_root)


def _task_brief(brief: str | None) -> str:
    if brief is not None:
        return brief
    prompt = "Task: "
    try:
        if sys.stdin.isatty():
            return input(prompt).strip()
        print(prompt, end="", flush=True)
        return sys.stdin.readline().strip()
    except (EOFError, OSError):
        return ""


#: Named from the registry rather than retyped: a hand-written list goes stale
#: the first time a runtime is added, and this one had -- it still said four
#: when six shipped.
_BUILTIN_AGENT_NAMES = ", ".join(runtime.id for runtime in runtimes.BUILTIN_RUNTIMES)
_SKILL_SET_HELP = (
    f"engineering skill set the worker works by ({', '.join([*SKILL_SETS, NO_SKILL_SET])}); "
    "only one this root enables in skills.sets, and omitted on a runtime that cannot load it"
)


class _HelmParser(argparse.ArgumentParser):
    """Folds a `--text` alias into its command's positional text.

    Most commands take free text as `--text`; a few took it only positionally.
    Those accept both now, and this is where the two spellings become one.
    Without `--text` in the arguments the positional stays required (nargs
    None), so every call shape that parsed before the alias -- options before,
    between or after the positionals -- parses exactly as it did.
    """

    _text_positional: argparse.Action | None = None

    def parse_known_args(self, args=None, namespace=None):
        positional = self._text_positional
        if positional is not None:
            optional = _names_text_option(sys.argv[1:] if args is None else args)
            positional.nargs = "?" if optional else None
            positional.required = not optional
        namespace, extras = super().parse_known_args(args, namespace)
        if positional is not None:
            option = namespace.text_option
            del namespace.text_option
            if namespace.text is not None and option is not None:
                self.error("give the text once: positionally or with --text, not both")
            if namespace.text is None:
                namespace.text = option
            if namespace.text is None:
                self.error("the text is required, positionally or with --text")
        return namespace, extras


def _names_text_option(args: list[str]) -> bool:
    """True when the arguments spell `--text` (or an abbreviation argparse accepts)."""
    for arg in args:
        if arg == "--":
            return False
        name = arg.split("=", 1)[0]
        if len(name) > 2 and name.startswith("--") and "--text".startswith(name):
            return True
    return False


def _add_text_argument(parser: argparse.ArgumentParser, help: str) -> None:
    assert isinstance(parser, _HelmParser)
    parser._text_positional = parser.add_argument("text", help=f"{help} (or pass it as --text)")
    parser.add_argument("--text", dest="text_option", metavar="TEXT", help="the same text, as an option")


def _build_parser() -> argparse.ArgumentParser:
    parser = _HelmParser(
        prog="helm",
        description="Thin local-first coordinator for isolated project workers",
    )
    parser.add_argument("--state-dir", help="local JSON state directory (or use HELM_STATE_DIR)")
    parser.add_argument(
        "--root",
        dest="helm_root",
        help="Helm root containing projects/ and state/ (or use HELM_ROOT)",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    init = commands.add_parser("init", help="create a Helm root layout")
    init.add_argument("init_root", nargs="?", default=".", help="Helm root (default: current directory)")
    init.add_argument("--root", dest="init_root_option", help="Helm root (alternative to ROOT)")

    run = commands.add_parser("run", help="discover a project and start one conversational task")
    run.add_argument("project_id")
    run.add_argument("--root", dest="run_root_option", help="Helm root (alternative to global --root)")
    run.add_argument("brief", nargs="?", help="task brief; omit it to be prompted")
    run.add_argument("--command", dest="worker_command_text", help="worker command, parsed without a shell")
    run.add_argument("--delivery", choices=("local", "pr"))
    run.add_argument("--domain", help="explicit domain override for ambiguous tasks")
    run.add_argument(
        "--no-domain", action="store_true", help="state that no domain applies to this task"
    )
    run.add_argument("--agent",
        help=f"agent runtime or configured profile for this task (built in: {_BUILTIN_AGENT_NAMES})")
    run.add_argument("--model",
        help="model this task runs on; overrides the project pin and HELM_MODEL. "
             "Pass 'runtime' to leave the choice to the runtime's own default, "
             "which is otherwise unreachable once a root default is set")
    run.add_argument("--effort", choices=EFFORT_LEVELS,
        help="reasoning effort for this task; overrides the project pin and "
        "HELM_EFFORT")
    run.add_argument("--ticket",
        help="tracker id for this work; goes in the branch name so a human can find it")
    run.add_argument(
        "--herdr",
        dest="herdr",
        action="store_true",
        default=True,
        help="spawn the delegated worker in a Helm-owned Herdr space when available (default)",
    )
    run.add_argument(
        "--no-herdr",
        dest="herdr",
        action="store_false",
        help="skip Herdr presentation; the worker is still delegated to the core process launcher",
    )
    run.add_argument(
        "--async",
        dest="asynchronous",
        action="store_true",
        default=True,
        help="return while the worker runs (default; keeps the session free for the next task)",
    )
    run.add_argument(
        "--wait",
        dest="asynchronous",
        action="store_false",
        help="block until the worker reaches a terminal state",
    )

    project = commands.add_parser("project", help="register and list projects")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    add = project_commands.add_parser("add", help="register a Git project")
    add.add_argument("name")
    add.add_argument("root")
    add.add_argument("--id", dest="project_id")
    add.add_argument("--delivery", choices=("local", "pr"), default="local")
    add.add_argument("--init-git", action="store_true", help="initialize a non-Git root")
    add.add_argument("--confirm", action="store_true", help="confirm explicit non-Git initialization")
    project_commands.add_parser("list", help="list registered projects")
    remove = project_commands.add_parser(
        "remove",
        help=(
            "forget a project whose work is over: archive its remaining records "
            "and drop it from the live state; refused while its directory is still "
            "under projects/ or anything of it is running or undelivered"
        ),
    )
    remove.add_argument("project_id")

    task = commands.add_parser("task", help="create, inspect, and deliver tasks")
    task_commands = task.add_subparsers(dest="task_command", required=True)
    create = task_commands.add_parser(
        "create",
        help="record one task for a project (its worktree comes with allocate or launch); "
        "a state-changing task needs the requirement and solution gates decided first",
    )
    create.add_argument("--project", required=True, dest="project_id")
    create.add_argument(
        "--new", action="store_true",
        help="start a deliberate second line of work for a ticket that already holds a worktree here",
    )
    create.add_argument("--brief", required=True)
    create.add_argument(
        "--shape", choices=TASK_SHAPES,
        help="how much ceremony the change gets: small (one review round at most, low effort, "
             "no evidence captures), standard (default), or critical (three rounds, high effort, "
             "full-suite evidence required before approval)",
    )
    create.add_argument("--shape-reason", default="", help="one line on why this shape; recorded on the task")
    reshape = task_commands.add_parser(
        "shape", help="change a task's shape -- after a review's shape check said the first one was wrong"
    )
    reshape.add_argument("task_id")
    reshape.add_argument("shape", choices=TASK_SHAPES)
    reshape.add_argument("--reason", default="", help="why; recorded with the old and new shape")
    create.add_argument("--delivery", choices=("local", "pr"))
    create.add_argument("--domain", help="explicit domain override for ambiguous tasks")
    create.add_argument("--no-domain", action="store_true")
    create.add_argument("--agent",
        help=f"agent runtime or configured profile for this task (built in: {_BUILTIN_AGENT_NAMES})")
    create.add_argument("--model",
        help="model this task runs on; overrides the project pin and HELM_MODEL. "
             "Pass 'runtime' to leave the choice to the runtime's own default, "
             "which is otherwise unreachable once a root default is set")
    create.add_argument("--effort", choices=EFFORT_LEVELS,
        help="reasoning effort for this task; overrides the project pin and "
        "HELM_EFFORT. A runtime that cannot express it refuses rather than "
        "dropping it")
    create.add_argument("--skill-set", help=_SKILL_SET_HELP)
    create.add_argument(
        "--blocked-by", action="append", default=[], metavar="TASK_ID",
        help="a task of the same project this one waits on; repeatable. Helm launches it only once every blocker is delivered",
    )
    create.add_argument(
        "--adopt-dirty-base", action="store_true",
        help="root only: move the project checkout's uncommitted changes (tracked and "
             "untracked, never .helm/) onto the new task's branch as its first commit and "
             "put the checkout back to HEAD; recorded on the task, kept under "
             "refs/helm/adopted/<task>, and refused if anything would be lost",
    )
    create.add_argument("--ticket",
        help="tracker id for this work; goes in the branch name so a human can find it")
    create.add_argument("--base",
        help="branch this one task starts from, overriding the project's "
        "configured base_branch; for a fix that must sit on a release branch. "
        "To change it for every task, set base_branch in .helm/project.json")
    create.add_argument(
        "--read-only", action="store_true",
        help="pure investigation/status work that changes nothing; exempt from the "
        "requirement/solution confirmation gates. Never pass this for work that edits anything",
    )
    amend = task_commands.add_parser(
        "amend",
        help="commander: append to the contract a live task's reviewer judges, "
             "when the scope widened after its gates were spent",
    )
    amend.add_argument("task_id")
    amend.add_argument("--text", required=True, help="what the contract now also covers")
    amend.add_argument("--confirm", action="store_true",
        help="required: this is the commander's own scope decision")
    for name, help_text in (
        ("allocate", "create the task's worktree and branch now, before any worker launches"),
        ("inspect", "show a task's full record, including an archived one"),
        ("approve", "commander: approve a task branch's reviewed tip and tree; "
                    "`task merge` requires it and any later change voids it"),
    ):
        task_commands.add_parser(name, help=help_text).add_argument("task_id")
    merge_cmd = task_commands.add_parser(
        "merge", help="commander: fast-forward an approved task branch into its base; "
        "run `task approve` first"
    )
    merge_cmd.add_argument("task_id")
    merge_cmd.add_argument(
        "--rebase", action="store_true",
        help="when the base moved on, replay the approved commits onto it and keep the "
        "approval only if every commit's patch is unchanged; refuses on conflict, and for "
        "tasks whose approval needed suite evidence",
    )
    provenance_cmd = task_commands.add_parser(
        "provenance",
        help="print the provenance block a pull request body carries: task, agent, model, effort, reviews, suite",
    )
    provenance_cmd.add_argument("task_id")
    provenance_cmd.add_argument("--json", dest="as_json", action="store_true")
    evidence_cmd = task_commands.add_parser(
        "evidence",
        help="record the full test-suite result for a task's current tip, as "
        "the structured evidence a reviewer reads",
    )
    evidence_cmd.add_argument("task_id")
    evidence_cmd.add_argument(
        "--tip", required=True, help="the commit the suite ran against"
    )
    evidence_cmd.add_argument(
        # Not dest="command": that is the top-level subparser's own attribute,
        # and taking it leaves the parse undispatchable.
        "--command", dest="suite_command", required=True,
        help="the command that ran, verbatim",
    )
    evidence_cmd.add_argument(
        "--exit", dest="exit_code", type=int, required=True,
        help="its exact, unmasked exit status",
    )
    evidence_cmd.add_argument(
        "--detail", help="JSON object of per-package or per-runner counts"
    )
    evidence_cmd.add_argument(
        "--cases", type=int, help="how many test cases actually ran, in total"
    )
    evidence_cmd.add_argument(
        "--check", dest="check_name", help="the declared project check this run satisfies, by name"
    )
    evidence_cmd.add_argument(
        "--suite", action="append", default=[], metavar="NAME=COUNT",
        help="how many cases one suite ran; repeat per suite (the counts add up)",
    )
    continue_cmd = task_commands.add_parser(
        "continue",
        help="run another round on a finished task, reusing its worktree and branch",
    )
    continue_cmd.add_argument("task_id")
    continue_cmd.add_argument(
        "--brief", required=True, help="what this round is for"
    )
    continue_round_kind = continue_cmd.add_mutually_exclusive_group(required=True)
    continue_round_kind.add_argument(
        "--read-only", dest="read_only", action="store_true",
        help="this round is pure investigation/status work that changes nothing; "
        "the worktree is locked so it cannot write to it",
    )
    continue_round_kind.add_argument(
        "--state-changing", dest="read_only", action="store_false",
        help="this round may edit and commit; gated by the requirement/solution "
        "decisions the same as a fresh worker task",
    )
    continue_cmd.add_argument("--skill-set", help=_SKILL_SET_HELP + "; silence keeps the task's")
    cleanup_cmd = task_commands.add_parser(
        "cleanup", help="remove a settled task's worktree and its own branch"
    )
    cleanup_cmd.add_argument("task_id")
    cleanup_cmd.add_argument(
        "--delete-branch",
        action="store_true",
        help=(
            "also delete the task branch when it still holds unmerged commits -- "
            "never when a remote holds none of them, since it is then their only copy"
        ),
    )
    discard_cmd = task_commands.add_parser(
        "discard",
        help="throw away a task's unwanted work: its worktree and its branch, even unpushed",
    )
    discard_cmd.add_argument("task_id")
    discard_cmd.add_argument(
        "--confirm", action="store_true", required=True,
        help="you have decided this work is unwanted; required",
    )
    discard_cmd.add_argument("--note", required=True, help="why the work is being discarded")
    discard_cmd.add_argument(
        "--force-dirty",
        action="store_true",
        help="also throw away uncommitted changes in the worktree, otherwise refused",
    )
    pr_cmd = task_commands.add_parser(
        "pr", help="push the task branch so the change can be reviewed on the remote"
    )
    pr_cmd.add_argument("task_id")
    pr_cmd.add_argument("--remote", default="origin")
    pr_cmd.add_argument("--confirm", action="store_true", help="authorize this push explicitly")
    pr_cmd.add_argument("--grant", dest="grant_id", help="push under a standing approval")
    pr_cmd.add_argument("--no-open", action="store_true", help="push only; do not create a PR")
    delivery_cmd = task_commands.add_parser(
        "delivery",
        help="correct a task's delivery policy to the one its work actually took",
    )
    delivery_cmd.add_argument("task_id")
    delivery_cmd.add_argument("policy", choices=("local", "pr"))
    pr_status = task_commands.add_parser(
        "pr-status", help="record the observed state of a task's pull request"
    )
    pr_status.add_argument("task_id")
    pr_status.add_argument("--state", required=True, choices=("open", "merged", "closed"))
    pr_status.add_argument("--url", default="")
    pr_status.add_argument("--comments", type=int)
    pr_status.add_argument("--checks", default="")
    pr_status.add_argument("--review-decision", default="")
    pr_status.add_argument("--merge-commit", default="")
    pr_status.add_argument(
        "--head-commit", default="",
        help="the PR head commit the forge merged; cleanup treats only what it reaches as delivered",
    )
    pr_sync = task_commands.add_parser(
        "pr-sync", help="read the recorded PR with gh and update Helm's PR status"
    )
    pr_sync.add_argument("task_id")
    cost = task_commands.add_parser(
        "cost",
        help=(
            "what a task's sessions consumed, from the runtimes' own transcripts; "
            "tokens, and dollars only where a run reported them"
        ),
    )
    cost.add_argument("task_id")
    cost.add_argument("--no-reviews", action="store_true", help="leave the reviewer tasks out")
    cost.add_argument("--json", action="store_true", dest="as_json")
    outcome_cmd = task_commands.add_parser(
        "outcome", help="show a task's work without merging it: diff, commits, artifacts"
    )
    outcome_cmd.add_argument("task_id")
    deliver = task_commands.add_parser(
        "deliver", help="copy a task's build outputs from its worktree into the project"
    )
    deliver.add_argument("task_id")
    deliver.add_argument(
        "--force", action="store_true", help="replace an existing differing file"
    )
    reopen = task_commands.add_parser(
        "reopen",
        help="record that you have read a failed or blocked task, so it can take another round",
    )
    reopen.add_argument("task_id")
    reopen.add_argument("--note", default="", help="what you found when you read it")

    approve = task_commands.choices["approve"]
    approve.add_argument("--note", default="")
    approve.add_argument(
        "--grant",
        dest="grant_id",
        help="approve under a standing approval instead of asking (see helm approval check)",
    )

    worker = commands.add_parser("worker", help="launch and receive worker messages")
    worker_commands = worker.add_subparsers(dest="worker_command", required=True)
    launch = worker_commands.add_parser(
        "launch", help="start a worker on an existing task in its task worktree"
    )
    launch.add_argument("task_id")
    launch.add_argument("--command", dest="worker_command_text", help="worker command, parsed without a shell")
    launch.add_argument("--domain", help="explicit domain override before launch")
    launch.add_argument("--agent",
        help=f"agent runtime or configured profile for this task (built in: {_BUILTIN_AGENT_NAMES})")
    launch.add_argument("--async", dest="asynchronous", action="store_true", help="return while worker runs")
    launch.add_argument(
        "--no-herdr", dest="herdr", action="store_false", default=True,
        help="start it as a bare process instead of a tab in the project's space",
    )
    round_cmd = worker_commands.add_parser(
        "round",
        help="send the next round to a task: into its live author session when "
        "one exists, or by relaunching when it does not",
    )
    round_cmd.add_argument("task_id")
    round_cmd.add_argument("--brief", required=True, help="what this round is for")
    round_kind = round_cmd.add_mutually_exclusive_group(required=True)
    round_kind.add_argument(
        "--read-only", dest="read_only", action="store_true",
        help="this round changes nothing; the worktree is locked",
    )
    round_kind.add_argument(
        "--state-changing", dest="read_only", action="store_false",
        help="this round may edit and commit",
    )
    round_cmd.add_argument(
        "--effort", choices=EFFORT_LEVELS,
        help="reasoning effort for THIS round; a rebase or evidence run "
        "rarely wants what the authoring round wanted",
    )
    round_cmd.add_argument(
        "--fresh", action="store_true",
        help="force a new worker even if the author session is still live "
        "(use on a scope change, where accumulated context misleads)",
    )
    for name, help_text in (
        ("poll", "read a worker's new output and messages once, and print its status"),
        ("wait", "block until a worker's assignment reaches a terminal state"),
    ):
        worker_commands.add_parser(name, help=help_text).add_argument("worker_id")
    report = worker_commands.add_parser("message", aliases=["report"])
    report.add_argument("worker_id")
    report.add_argument("--type", required=True, choices=(
        "status", "result", "blocker", "failure", "approval-needed", "artifact", "question",
    ))
    report.add_argument("--text", default="")
    report.add_argument(
        "--action",
        # `merge` is deliberately absent: no worker performs Helm's merge, so it
        # is not something a worker can ask to be authorized for. It finishes,
        # reports, and the branch is reviewed with helm task approve.
        choices=sorted(PROTECTED_ACTIONS - {"merge"}),
        help="with --type approval-needed: the exact protected action being asked for",
    )
    report.add_argument("--status", choices=("running", "completed", "blocked", "failed", "approval-needed"))
    report.add_argument(
        "--subject",
        help=(
            "with --type approval-needed from a task lead: the task whose branch the "
            "action is about, so the authorization binds to that branch and tree "
            "rather than to the task lead's own workspace"
        ),
    )
    report.add_argument("--path")
    report.add_argument(
        "--review-round",
        metavar="EPISODE",
        help=(
            "with --type result from a reviewer: the review round the verdict "
            "answers, exactly as its handoff named it"
        ),
    )
    report.add_argument("--payload", help="JSON object payload")
    report.add_argument(
        "--wait", nargs="?", const=100.0, type=float, metavar="SECONDS",
        help=(
            "with --type question: block until Helm answers and print the answer, "
            "up to SECONDS (default 100, under a harness tool timeout); exit 3 when "
            "it is still unanswered, and wait again with helm worker inbox --wait"
        ),
    )

    reconcile = worker_commands.add_parser(
        "reconcile",
        help=(
            "set a live-but-recorded-dead worker back to running; root-only, "
            "requires --evidence of life"
        ),
    )
    reconcile.add_argument("worker_id")
    reconcile.add_argument(
        "--evidence", default="",
        help="what shows the session is alive despite the record",
    )

    stop = worker_commands.add_parser(
        "stop", help="stop a running worker and settle its task as abandoned"
    )
    stop.add_argument("worker_id")
    stop.add_argument(
        "--reason", default="", help="why it was stopped; recorded on the task"
    )

    action_start = worker_commands.add_parser(
        "action-start",
        help="a worker's own pre-action gate: validate and spend one authorization",
    )
    action_start.add_argument("worker_id")

    withdraw = worker_commands.add_parser(
        "withdraw",
        help="take back this session's own unspent approval request",
    )
    withdraw.add_argument("worker_id")
    withdraw.add_argument(
        "--reason", default="",
        help="why it is no longer needed; it lands on the record",
    )

    answer = worker_commands.add_parser(
        "answer", help="answer a worker's question from the task goal and let it continue"
    )
    answer.add_argument("worker_id")
    answer.add_argument("--text", required=True, help="the answer, in the worker's own terms")
    answer.add_argument(
        "--force", action="store_true",
        help="send even though this worker was answered moments ago (two drivers racing)",
    )

    feedback_hook = worker_commands.add_parser(
        "feedback",
        help=(
            "the worker's prompt hook: record the prompt on stdin as unverified "
            "pane input on its task; prints nothing"
        ),
    )
    feedback_hook.add_argument("worker_id")

    inbox = worker_commands.add_parser(
        "inbox",
        help=(
            "read the messages Helm left for a worker and mark them read; "
            "a worker reads its own"
        ),
    )
    inbox.add_argument("worker_id", nargs="?", help="defaults to the calling worker")
    inbox.add_argument(
        "--changes", action="store_true",
        help="print only what arrived since the last read, and nothing when nothing did -- for a watch loop",
    )
    inbox.add_argument(
        "--wait", type=float, metavar="SECONDS",
        help="block until a message arrives or SECONDS pass (exit 3 on timeout)",
    )
    inbox.add_argument(
        "--peek", action="store_true", help="show unread messages without marking them read",
    )

    interrupt = worker_commands.add_parser(
        "interrupt",
        help=(
            "send Escape into a worker's session, deliberately: stop what it is "
            "doing without stopping it"
        ),
    )
    interrupt.add_argument("worker_id")

    evaluate = commands.add_parser(
        "eval",
        help=(
            "replay closed tickets on the single-agent, delegated and helm arms and "
            "score them against what shipped"
        ),
    )
    eval_commands = evaluate.add_subparsers(dest="eval_command", required=True)
    corpus_add = eval_commands.add_parser("add", help="register a closed ticket in the corpus")
    corpus_add.add_argument("ticket")
    corpus_add.add_argument("--base", required=True, help="commit the shipped fix started from")
    corpus_add.add_argument("--merge", required=True, help="commit the shipped fix landed as")
    corpus_add.add_argument("--brief-file", required=True, help="file holding the ticket's own description")
    corpus_add.add_argument("--title", default="")
    corpus_add.add_argument("--pr", type=int)
    eval_commands.add_parser("list", help="the corpus and every run's state")
    settings_cmd = eval_commands.add_parser(
        "settings", help="merge a JSON file into the corpus settings (projects, repo, judge, checks)"
    )
    settings_cmd.add_argument("file")
    run_cmd = eval_commands.add_parser("run", help="start one ticket on one arm")
    run_cmd.add_argument("ticket")
    run_cmd.add_argument("--arm", required=True, choices=evaluation_module.ARMS)
    run_cmd.add_argument("--model", help="model for the single or delegated arm's agent")
    run_cmd.add_argument(
        "--effort", choices=EFFORT_LEVELS,
        help="effort for the single or delegated arm's agent; overrides the corpus setting",
    )
    run_cmd.add_argument(
        "--restart", action="store_true",
        help="abandon a run still marked running (its record is kept aside) and start again",
    )
    status_cmd = eval_commands.add_parser("status", help="collect finished runs and judges, then show them")
    status_cmd.add_argument("ticket", nargs="?")
    checks_cmd = eval_commands.add_parser("checks", help="run the corpus check commands in a run's checkout")
    checks_cmd.add_argument("ticket")
    checks_cmd.add_argument("--arm", required=True, choices=evaluation_module.ARMS)
    judge_cmd = eval_commands.add_parser("judge", help="score a run's candidate against the shipped change")
    judge_cmd.add_argument("ticket")
    judge_cmd.add_argument("--arm", required=True, choices=evaluation_module.ARMS)
    judge_cmd.add_argument(
        "--anyway", action="store_true",
        help="judge a run marked contaminated; the contamination stays on its record",
    )
    sanitize_cmd = eval_commands.add_parser(
        "sanitize",
        help=(
            "strip an arm's repository to the history a ticket starts from -- what every "
            "run does first; here to do it by hand and see what it removes"
        ),
    )
    sanitize_cmd.add_argument("ticket")
    sanitize_cmd.add_argument("--arm", required=True, choices=evaluation_module.ARMS)
    note_cmd = eval_commands.add_parser(
        "note", help="attach a note to a run -- a confound, an incident, anything the numbers need beside them"
    )
    note_cmd.add_argument("ticket")
    note_cmd.add_argument("--arm", required=True, choices=evaluation_module.ARMS)
    note_cmd.add_argument("--text", required=True)
    eval_commands.add_parser("report", help="every ticket, every arm, side by side")

    adopt = commands.add_parser(
        "adopt",
        help=(
            "bring a repository under Helm in one command: clone or take it in place under "
            "projects/, describe it in .helm/project.json, register it, and run the preflight"
        ),
    )
    adopt.add_argument("path", help="the repository; cloned into projects/<id> unless it is already there")
    adopt.add_argument("--id", dest="project_id", help="project id (default: the directory name)")
    adopt.add_argument("--label", help="display name (default: the id)")
    adopt.add_argument("--delivery", choices=("local", "pr"), default="local")
    adopt.add_argument("--domain", dest="domains", action="append", help="domain default; repeatable (default: software-delivery)")
    adopt.add_argument("--base-branch", help="pin the base branch instead of resolving it from the remote")
    adopt.add_argument(
        "--no-lead", "--no-foreman", dest="no_foreman", action="store_true",
        help="this project is driven by the coordinator directly, with no task lead",
    )
    adopt.add_argument("--no-review", action="store_true", help="skip the independent review loop for this project")
    adopt.add_argument("--agent", help=f"pin every worker of this project to a runtime (built in: {_BUILTIN_AGENT_NAMES})")
    adopt.add_argument("--model", help="pin the model")
    adopt.add_argument("--effort", choices=EFFORT_LEVELS, help="pin the effort")

    ledger_cmd = commands.add_parser(
        "ledger",
        help="what each task cost and what came of it, per task, from Helm's own records",
    )
    ledger_cmd.add_argument("--days", type=float, default=7.0, help="window, in days (default 7)")
    ledger_cmd.add_argument("--project", dest="project_id", help="one project only")
    ledger_cmd.add_argument("--json", dest="as_json", action="store_true")

    state_cmd = commands.add_parser(
        "state",
        help="measure the live state document, and archive the records nothing can change",
    )
    state_commands = state_cmd.add_subparsers(dest="state_command", required=True)
    state_commands.add_parser("stats", help="size and counts of the live document and the archive")
    state_archive = state_commands.add_parser(
        "archive",
        help=(
            "move every cleaned-up, settled task -- with its workers, messages and "
            "artifacts -- into state/archive/tasks/<id>.json"
        ),
    )
    state_archive.add_argument("task_id", nargs="*", help="only these tasks; default: every eligible task")
    state_archive.add_argument("--dry-run", action="store_true", help="say what would move and move nothing")
    state_archive.add_argument(
        "--reconcile", action="store_true",
        help="probe a branch or worker directory the record still claims, once, and mark it removed when it is gone",
    )
    state_tidy = state_commands.add_parser(
        "tidy",
        help=(
            "close the decisions and follow-ups nothing can act on: gates whose task "
            "was delivered, cleaned up or retried, and any item whose task has been archived"
        ),
    )
    state_tidy.add_argument("--project", dest="project_id", help="one project only")
    state_tidy.add_argument("--dry-run", action="store_true", help="say what would close and change nothing")

    agent = commands.add_parser("agent", help="list and check configured worker profiles")
    agent_commands = agent.add_subparsers(dest="agent_command", required=True)
    agent_commands.add_parser("list", help="list configured profiles without launching anything")
    agent_check = agent_commands.add_parser(
        "check", help="check profile commands and live availability checks"
    )
    agent_check.add_argument(
        "--probe", action="store_true",
        help="ask each built-in runtime to actually answer; costs one real call each",
    )
    agent_models = agent_commands.add_parser(
        "models",
        help="query live model catalogues and classify explicitly-free models (read-only)",
        description=(
            "Query the catalogue commands the launchable built-in runtimes "
            "publish (pi --list-models, opencode models) with a bounded "
            "timeout, and report exact model ids. Free is classified only "
            "from an explicit marker in the id itself; everything else is "
            "unknown. Reads no credential store and writes nothing."
        ),
    )
    agent_models.add_argument(
        "--json", dest="agent_models_json", action="store_true",
        help="emit the machine-readable report",
    )

    # Read-only, so it is deliberately open to every caller: a worker that can
    # tell a broken root from a broken brief escalates the right one.
    doctor_cmd = commands.add_parser(
        "doctor",
        help="read-only preflight of this Helm root, and optionally one project",
        description=(
            "Inspect a Helm root without changing it. Exits 0 when nothing is "
            "an error (warnings do not change that), 1 when an error was found, "
            "and 2 when doctor could not run. Reports executable presence for "
            "named runtimes; it never runs a provider auth, status, or model "
            "command, and never reads a credential store. See docs/doctor.md."
        ),
    )
    doctor_cmd.add_argument(
        "--project", dest="doctor_project", help="also run checks for one managed project"
    )
    doctor_cmd.add_argument(
        "--probe-runtimes", action="store_true",
        help="also run each installed agent's --help to catch an effort flag "
        "Helm records but the CLI no longer publishes (starts processes, so "
        "it is opt-in)"
    )
    doctor_cmd.add_argument(
        "--json", dest="doctor_json", action="store_true", help="emit the machine-readable report"
    )

    prefs_cmd = commands.add_parser(
        "prefs",
        help="inspect and update this root's local operator preferences",
        description=(
            "Root-local, Git-ignored, non-secret operator preferences. Only the "
            "keys listed by `helm prefs keys` are accepted; anything else is "
            "refused rather than stored, so this never becomes a credential file."
        ),
    )
    prefs_commands = prefs_cmd.add_subparsers(dest="prefs_command", required=True)
    prefs_commands.add_parser("path", help="print where this root's preferences file lives")
    prefs_commands.add_parser("show", help="show the effective preferences and their sources")
    prefs_commands.add_parser("keys", help="list the supported preference keys")
    prefs_set = prefs_commands.add_parser("set", help="set one preference, atomically")
    prefs_set.add_argument("key", help="a key from `helm prefs keys`")
    prefs_set.add_argument("value", nargs="+", help="one value, or several for a list key")
    prefs_unset = prefs_commands.add_parser("unset", help="remove one preference")
    prefs_unset.add_argument("key")
    prefs_commands.add_parser(
        "migrate", help="copy legacy state.config exclusions into the preferences file"
    )

    herdr = commands.add_parser("herdr", help="present tasks in Herdr when available")
    herdr_commands = herdr.add_subparsers(dest="herdr_command", required=True)
    herdr_launch = herdr_commands.add_parser("launch", help="launch a task in a project Herdr workspace")
    herdr_launch.add_argument("task_id")
    herdr_launch.add_argument("--command", dest="worker_command_text", help="worker command, parsed without a shell")
    herdr_launch.add_argument("--domain", help="explicit domain override before launch")
    herdr_launch.add_argument("--agent",
        help=f"agent runtime or configured profile for this task (built in: {_BUILTIN_AGENT_NAMES})")
    herdr_launch.add_argument(
        "--async", dest="asynchronous", action="store_true", default=True
    )
    herdr_launch.add_argument("--wait", dest="asynchronous", action="store_false")
    for name in ("poll", "cleanup"):
        herdr_commands.add_parser(name).add_argument("task_id")
    herdr_wait = herdr_commands.add_parser("wait")
    herdr_wait.add_argument("task_id")
    # Stated here rather than left to the adapter's default, because `None`
    # there means "wait until terminal".  This command is the bounded probe.
    herdr_wait.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_WAIT_TIMEOUT,
        help="bounded wait in seconds (default: 5); expiry reports the worker still running",
    )
    cleanup_project = herdr_commands.add_parser("cleanup-project", help="close Helm-owned tabs and a project workspace")
    cleanup_project.add_argument("project_id")
    herdr_commands.add_parser("cleanup-coordinator", help="close Helm's coordinator workspace")
    herdr_commands.add_parser(
        "relabel", help="rename Helm's own spaces and tabs to the short panel-readable scheme"
    )

    domain_cmd = commands.add_parser(
        "domain", help="list domains and what each one applies to"
    )
    domain_cmd.add_subparsers(dest="domain_command", required=True).add_parser(
        "list", help="show every domain and the work it applies to"
    )

    guide_cmd = commands.add_parser(
        "guide",
        help="print one domain's knowledge and guardrails in full -- what a worker's context indexed",
    )
    guide_cmd.add_argument("domain_id")

    skills_cmd = commands.add_parser(
        "skills", help="show a project's task-varying skills and what is wrong with any"
    )
    skills_cmd.add_argument("project_id")
    skills_cmd.add_argument(
        "--agent", dest="agent", default=None,
        help="the runtime the work would run on, which decides the runtime-specific root read",
    )
    skills_cmd.add_argument(
        "--brief", dest="brief", default=None,
        help="try a brief and show which skills it would select, and why",
    )

    status = commands.add_parser("status", help="show active tasks and recent results")
    status.add_argument("--project", dest="project_id")

    watchdog = commands.add_parser(
        "watchdog",
        help=(
            "the backstop when the reporting chain does not fire: check "
            "outside a conversation and notify when something needs the commander's attention"
        ),
    )
    watchdog_commands = watchdog.add_subparsers(dest="watchdog_command", required=True)
    watchdog_commands.add_parser(
        "restart",
        help="restart the running watchdog so it picks up the code on disk",
    )
    watchdog_run = watchdog_commands.add_parser("run", help="check now, then on an interval")
    watchdog_run.add_argument("--interval", type=int, default=WATCHDOG_DEFAULT_INTERVAL)
    watchdog_run.add_argument(
        "--once", action="store_true", help="check once and exit (what a scheduler calls)"
    )
    for target_parser in (watchdog_run,):
        target_parser.add_argument(
            "--no-heal", action="store_true",
            help="report deaths but never act on them; by default a worker that reads as dead on two "
                 "checks a minute apart is stopped, a dead task lead replaced, a driverless project re-driven",
        )
        target_parser.add_argument(
            "--notify-command",
            help="a shell command run on every notification, with HELM_TITLE and HELM_MESSAGE "
                 "in its environment and the pending list on stdin -- a chat message, a phone",
        )
        target_parser.add_argument(
            "--remind-after", type=float, default=watchdog_module.DEFAULT_REMIND_MINUTES,
            help="minutes before a list that still stands unchanged is said again; 0 never",
        )
    watchdog_install = watchdog_commands.add_parser(
        "install", help="generate and load this platform's scheduler entry"
    )
    watchdog_install.add_argument(
        "--interval", type=int, default=WATCHDOG_DEFAULT_INTERVAL
    )
    watchdog_install.add_argument(
        "--notify-command", default="",
        help="a shell command the scheduled watchdog runs on every notification (see run --notify-command); "
             "keep secrets in that command's own configuration, not on this line",
    )
    watchdog_install.add_argument(
        "--remind-after", type=float, default=watchdog_module.DEFAULT_REMIND_MINUTES,
        help="minutes before a standing list is said again; 0 never",
    )
    watchdog_install.add_argument("--no-heal", action="store_true", help="install without healing (see run --no-heal)")
    watchdog_commands.add_parser("uninstall", help="remove the scheduler entry")

    pending = commands.add_parser(
        "pending",
        help=(
            "only what is waiting on a human, in a few lines -- silent when "
            "nothing is. Built for an automatic per-turn check"
        ),
    )
    pending.add_argument(
        "--heal",
        action="store_true",
        help=(
            "act on hard evidence of death: a running worker whose process is "
            "provably gone is stopped so its task can move, and a dead FOREMAN "
            "is replaced with a fresh appointment that composes its own "
            "catch-up brief from the project record. Stalled or erroring "
            "workers are reported, never touched -- thinking is not dying. "
            "Built for the unattended watch, where a silent task lead death "
            "otherwise waits on a human noticing"
        ),
    )
    pending.add_argument(
        "--changes",
        action="store_true",
        help=(
            "print only what is NEW since the last --changes call, and nothing "
            "else. For an unattended watch, where re-printing the current state "
            "on every poll is noise that buries the one new line. An item is "
            "remembered for 30 minutes after it was last seen, so one that "
            "clears and comes back within that window is not announced again, "
            "and one that stays gone longer is announced afresh"
        ),
    )

    ack = commands.add_parser(
        "ack",
        help="mark a project's owed reports as relayed to the commander",
    )
    ack.add_argument("project_id", help="project whose reports were relayed")
    ack.add_argument(
        "entry_ids",
        nargs="*",
        help="specific situation entry ids; omit to acknowledge every owed report",
    )

    ask = commands.add_parser(
        "ask",
        help="record that the coordinator put a question to the commander, "
             "and report what has been asked",
    )
    ask_commands = ask.add_subparsers(dest="ask_command", required=True)
    ask_record = ask_commands.add_parser(
        "record", help="record one question put to the commander"
    )
    ask_record.add_argument(
        "project_id",
        nargs="?",
        default=None,
        help="optional; omit for an ask that belongs to no single project",
    )
    ask_record.add_argument(
        "--reason",
        required=True,
        choices=list(COMMANDER_ASK_REASONS),
        help="authorization: a protected action only a human may decide. "
             "ambiguity: the brief did not say and the coordinator could not "
             "resolve it. escalation: a worker's obstacle arriving upward.",
    )
    ask_record.add_argument("--text", required=True, help="what was asked")
    ask_record.add_argument("--task", dest="task_id", default=None)
    ask_show = ask_commands.add_parser(
        "show", help="what has been asked of the commander, by reason"
    )
    ask_show.add_argument("project_id", nargs="?", default=None)

    watch = commands.add_parser(
        "watch", help="check every running worker's health without opening its UI"
    )
    watch.add_argument(
        "--silence",
        type=float,
        default=None,
        help="seconds of silence before a worker is called stalled (default: 300)",
    )
    watch.add_argument(
        "--nudge",
        action="store_true",
        help="ask each silent worker for a status push (once per worker)",
    )

    pr = commands.add_parser(
        "pr", help="watch open pull requests and wake each one's task lead when it changes"
    )
    pr_commands = pr.add_subparsers(dest="pr_command", required=True)
    pr_watch = pr_commands.add_parser(
        "watch",
        help=(
            "read every open PR that is due a look and deliver what changed to its "
            "task lead; the same pass helm watch, the watchdog and pending --changes run"
        ),
    )
    pr_watch.add_argument("--once", action="store_true", help="run one pass and exit")
    pr_watch.add_argument(
        "--interval", type=float, default=30.0,
        help="seconds between passes without --once (each PR is still read at most every 120s)",
    )

    foreman = commands.add_parser(
        "lead", aliases=["foreman"],
        help="put a task lead in charge of one unit of work",
    )
    foreman.add_argument("project_id")
    foreman.add_argument("--agent",
        help=f"agent runtime or configured profile for the task lead (built in: {_BUILTIN_AGENT_NAMES})")
    foreman.add_argument("--model",
        help="model the task lead runs on; overrides the project pin and HELM_MODEL. "
             "Pass 'runtime' to leave the choice to the runtime's own default")
    foreman.add_argument("--effort", choices=EFFORT_LEVELS,
        help="reasoning effort for the task lead; overrides the project pin and HELM_EFFORT")
    foreman.add_argument("--command", dest="worker_command_text",
        help="task lead command, parsed without a shell")
    foreman.add_argument(
        "--no-herdr", dest="herdr", action="store_false", default=True,
        help="start the task lead as a plain process instead of in the project's space",
    )
    foreman.add_argument(
        "--ticket",
        help="the tracker id this driver is for; it becomes the driver's name",
    )
    foreman.add_argument(
        "--brief",
        help="what this driver is being appointed to drive; it names the driver "
        "when there is no ticket, and it opens the driver's own document",
    )
    foreman.add_argument(
        "--new", dest="new_lead", action="store_true", default=False,
        help="appoint a driver for a separate unit of work beside the project's "
        "existing one, instead of reporting that it already has one",
    )

    route = commands.add_parser(
        "route",
        help="hand a request to one project's task lead and return immediately",
    )
    route.add_argument("project_id")
    _add_text_argument(route, "the request text for that project's task lead")
    route.add_argument("--agent",
        help="agent runtime or configured profile for a task lead route appoints "
        f"(built in: {_BUILTIN_AGENT_NAMES}); ignored if the project already has one")
    route.add_argument("--model",
        help="model for a task lead route appoints; overrides the project pin and HELM_MODEL; "
        "ignored if the project already has one")
    route.add_argument("--command", dest="worker_command_text",
        help="task lead command, parsed without a shell; only used if route appoints a task lead")
    route.add_argument(
        "--no-herdr", dest="herdr", action="store_false", default=True,
        help="appoint a missing task lead as a plain process instead of in the project's space",
    )
    route.add_argument(
        "--ticket",
        help="the tracker id this request is about; it becomes the driver's "
        "name, so a report about it reads without a lookup. Taken from the "
        "request text when it names one and this is not given",
    )
    route.add_argument(
        "--new", dest="new_lead", action="store_true", default=False,
        help="appoint a driver for THIS request instead of handing it to the "
        "project's existing one -- use it when the request is a separate unit "
        "of work that should run beside the others, not a follow-up to one",
    )

    board = commands.add_parser(
        "board", help="write a single page showing what every agent produced"
    )
    board.add_argument("--out", help="output path (default: <state>/board.html)")
    board.add_argument("--open", dest="open_it", action="store_true", help="open it after writing")

    reflect = commands.add_parser(
        "reflect", help="assemble recent evidence for a reflection on how Helm is working"
    )
    reflect.add_argument("--hours", type=float, default=24.0)

    tail = commands.add_parser("tail", help="show a worker's decoded terminal output")
    tail.add_argument("worker_id")
    tail.add_argument("-n", "--lines", type=int, default=40)

    approval = commands.add_parser(
        "approval", help="grant, list, and revoke standing approvals a human decided in advance"
    )
    approval_commands = approval.add_subparsers(dest="approval_command", required=True)
    grant = approval_commands.add_parser(
        "grant", help="pre-authorize one protected action so Helm need not ask again"
    )
    grant.add_argument("action", choices=sorted(GRANTABLE_ACTIONS))
    grant.add_argument(
        "--stale-days", type=int, default=None,
        help="cleanup grants only: also shed failed, never-launched and undelivered tasks older than this many days",
    )
    grant.add_argument("--project", dest="project_id", help="limit to one project (default: all)")
    grant.add_argument("--note", required=True, help="what this permits and why (required)")
    project_release = project_commands.add_parser(
        "release",
        help="let go of what a finished project still holds, and report what it kept",
    )
    project_release.add_argument("project_id")
    status_cmd = project_commands.add_parser(
        "status", help="everything needed to take a project over mid-stream"
    )
    status_cmd.add_argument("project_id")
    status_cmd.add_argument(
        "--all", action="store_true",
        help=f"show every entry of each list, not only the newest {STATUS_LIST_SHOWN}",
    )
    note_cmd = project_commands.add_parser(
        "note", help="record one line of context Helm cannot derive"
    )
    note_cmd.add_argument("project_id")
    _add_text_argument(note_cmd, "the line of context")
    note_cmd.add_argument("--supersedes", default="")
    action_cmd = project_commands.add_parser(
        "action", help="record one commander-visible follow-up or decision item"
    )
    action_cmd.add_argument("project_id")
    _add_text_argument(action_cmd, "the follow-up or decision item")
    action_cmd.add_argument("--source", default="helm")
    action_cmd.add_argument("--task", dest="task_id")
    resolve_cmd = project_commands.add_parser(
        "resolve", help="close one follow-up or decision item by hand, on your word"
    )
    resolve_cmd.add_argument("project_id")
    resolve_cmd.add_argument("item_id")
    resolve_cmd.add_argument("--note", default="", help="why; kept on the item")
    domain_cmd = project_commands.add_parser(
        "domain", help="set the default domain every task on this project resolves to"
    )
    domain_cmd.add_argument("project_id")
    domain_cmd.add_argument(
        "domains", nargs="*", help="domain ids; pass none to clear the default"
    )

    list_grants = approval_commands.add_parser("list", help="list standing approvals")
    list_grants.add_argument(
        "--all", dest="include_revoked", action="store_true", help="include revoked grants"
    )
    revoke_grant = approval_commands.add_parser("revoke", help="withdraw a standing approval")
    revoke_grant.add_argument("grant_id")
    revoke_grant.add_argument("--note", default="")
    check_grant = approval_commands.add_parser(
        "check", help="report whether a standing approval covers an action"
    )
    check_grant.add_argument("action", choices=sorted(GRANTABLE_ACTIONS))
    check_grant.add_argument("--project", dest="project_id")
    release_hold = approval_commands.add_parser(
        "release",
        help="authorize the protected action a paused task asked for, and let its worker continue",
    )
    release_hold.add_argument("task_id")
    release_hold.add_argument(
        "--action",
        required=True,
        # Same list a worker may ask for. Merging is reviewed and performed
        # through helm task approve / helm task merge, never authorized here.
        choices=sorted(PROTECTED_ACTIONS - {"merge"}),
        help="the exact action being authorized; it must match what was asked for",
    )
    release_hold.add_argument("--note", default="", help="why this was authorized")
    # Exactly one authority, stated. Allowing both let --confirm silently
    # discard a named grant, and allowing neither auto-selected one.
    authority_choice = release_hold.add_mutually_exclusive_group(required=True)
    authority_choice.add_argument(
        "--confirm", action="store_true", help="the commander is authorizing it now"
    )
    authority_choice.add_argument(
        "--grant", dest="grant_id", help="authorize under one standing approval instead"
    )
    release_hold.add_argument(
        "--text", default="", help="what to say to the worker (default: a plain go-ahead)"
    )
    repair_hold = approval_commands.add_parser(
        "repair",
        help="recover a task stranded on an approval, including one from an older Helm",
    )
    repair_hold.add_argument("task_id")
    repair_hold.add_argument(
        "--note", default="", help="why it is being repaired; recorded on the task"
    )

    feedback = commands.add_parser(
        "feedback",
        help="pane input typed into a worker's session: steering, never authority",
    )
    feedback_commands = feedback.add_subparsers(dest="feedback_command", required=True)
    feedback_accept = feedback_commands.add_parser(
        "accept",
        help="commander: mark one pane-input record as your own words (still not an approval)",
    )
    feedback_accept.add_argument("feedback_id")

    gate = commands.add_parser(
        "gate",
        help="propose (task lead) and decide (commander) the requirement/solution gates",
    )
    gate_commands = gate.add_subparsers(dest="gate_command", required=True)
    gate_propose = gate_commands.add_parser(
        "propose", help="task lead: propose the requirement or solution contract for a task"
    )
    gate_propose.add_argument("task_id", help="the task lead's own task")
    gate_propose.add_argument("--type", dest="gate_type", required=True,
        choices=("requirement", "solution"))
    gate_propose.add_argument("--text", required=True,
        help="the concise contract: for requirement, goal/scope/exclusions/acceptance "
        "evidence; for solution, approach/boundaries/verification/risks")
    gate_decide = gate_commands.add_parser(
        "decide", help="commander: confirm or skip a proposed gate"
    )
    gate_decide.add_argument("task_id")
    gate_decide.add_argument("--type", dest="gate_type", required=True,
        choices=("requirement", "solution"))
    gate_decide_choice = gate_decide.add_mutually_exclusive_group(required=True)
    gate_decide_choice.add_argument("--confirm", action="store_true")
    gate_decide_choice.add_argument("--skip", action="store_true")
    gate_decide.add_argument("--note", default="", help="why, if useful to record")

    authority = commands.add_parser(
        "authority",
        help="configure the capability this root's protected commands require",
    )
    authority_commands = authority.add_subparsers(dest="authority_command", required=True)
    authority_commands.add_parser(
        "init", help="generate this root's authorization capability (the value is never printed)"
    )
    authority_commands.add_parser(
        "status", help="report whether protected commands require a capability here"
    )
    learning = commands.add_parser(
        "learning", aliases=["learn"], help="propose, review, and apply domain learnings"
    )
    learning_commands = learning.add_subparsers(dest="learning_command", required=True)
    propose = learning_commands.add_parser(
        "propose", help="extract candidate learning proposals from a completed task"
    )
    propose.add_argument("task_id")
    propose.add_argument("--domain")
    propose.add_argument("--fact", help="one concise fact/rule; omit to extract result/artifact candidates")
    propose.add_argument("--rationale")
    propose.add_argument("--confidence", type=float)
    propose.add_argument("--artifact", dest="artifact_ids", action="append")
    propose.add_argument("--message", dest="message_ids", action="append")
    list_learning = learning_commands.add_parser("list", help="list learning proposals")
    list_learning.add_argument("--domain")
    list_learning.add_argument("--status", choices=("proposed", "approved", "rejected", "applied"))
    list_learning.add_argument("--task", dest="task_id")
    inspect_learning = learning_commands.add_parser("inspect", help="inspect a learning proposal")
    inspect_learning.add_argument("proposal_id")
    edit_learning = learning_commands.add_parser("edit", help="edit an unapproved learning proposal")
    edit_learning.add_argument("proposal_id")
    edit_learning.add_argument("--fact")
    edit_learning.add_argument("--rationale")
    edit_learning.add_argument("--confidence", type=float)
    for name in ("approve", "reject"):
        action = learning_commands.add_parser(name)
        action.add_argument("proposal_id")
        action.add_argument("--note", default="")
        action.add_argument("--actor", default="user")
    teach = learning_commands.add_parser(
        "teach", help="state a rule in your own words and apply it at once, to a domain or one project"
    )
    teach.add_argument("fact")
    teach.add_argument("--domain", help="every project that resolves this domain gets it")
    teach.add_argument("--project", dest="project_id", help="this project alone gets it")
    teach.add_argument("--note", default="", help="why; kept as the fact's provenance")
    mine = learning_commands.add_parser(
        "mine", help="propose rules from review findings and answers that recur across tasks"
    )
    mine.add_argument("--days", type=float, default=14.0)
    mine.add_argument("--dry-run", action="store_true", help="show the clusters; propose nothing")
    triage = learning_commands.add_parser(
        "triage", help="the proposals that wait, one line each; decide several in one command"
    )
    triage.add_argument("--task", dest="task_id")
    triage.add_argument("--project", dest="project_id")
    triage.add_argument("--approve", default="", help="comma-separated proposal ids: approve and apply")
    triage.add_argument("--reject", default="", help="comma-separated proposal ids")
    triage.add_argument("--scope", choices=("domain", "project"), default="domain")
    triage.add_argument("--note", default="")
    learning_commands.add_parser("stats", help="how the knowledge loop is doing: proposed, applied, stale, by origin")
    apply_learning = learning_commands.add_parser(
        "apply", help="append an approved proposal to domain or project knowledge"
    )
    apply_learning.add_argument("proposal_id")
    apply_learning.add_argument("--actor", default="user")
    apply_learning.add_argument(
        "--scope",
        choices=("domain", "project"),
        default="domain",
        help="'project' writes the project's own .helm/knowledge.md instead, "
        "for a fact true of this project and no other",
    )

    review = commands.add_parser(
        "review", help="run an independent reviewer, on a model other than the author's, "
        "against a task's commits (or a read-only task's outputs) until both agents agree"
    )
    review.add_argument("task_id")
    review.add_argument("--reviewer-agent", help="force a reviewer runtime")
    review.add_argument("--reviewer-model",
        help="the reviewer's model, above the root's review.model preference. Pass "
             "'runtime' to leave the choice to the reviewer runtime's own default -- "
             "with neither, a project pin or root model.default intercepts it, and a "
             "model equal to the author's is refused")
    review.add_argument("--reviewer-effort", choices=EFFORT_LEVELS,
        help="reasoning effort for the reviewer; unset leaves the runtime's own default")
    review.add_argument("--skill-set",
        help=f"skill set the reviewer reviews by ({', '.join([*REVIEW_SKILL_SETS, NO_SKILL_SET])}); "
             "overrides the root's review.skill_set, must be enabled in skills.sets, "
             "and is omitted on a runtime that cannot load it")
    review.add_argument(
        "--rounds", type=int, default=None,
        help="bounded disagreement rounds; default from the task's shape (small 1, standard 2, critical 3)",
    )
    review.add_argument("--timeout", type=float, default=1800.0)

    inspect = commands.add_parser("inspect", help="alias for task inspect")
    inspect.add_argument("task_id")
    return parser


def _run_worker_on_pty(command: list[str], cwd: str, env: dict[str, str], log: Any) -> int:
    """Run a worker on a pseudo-terminal, mirroring it to the pane and the log.

    An interactive agent only renders when it owns a TTY, and a pipe is not one.
    The runner therefore allocates a pty for the worker, proxies the pane's
    keystrokes into it, and copies everything it produces to both the pane and
    Helm's bounded log.  Capture and visibility stop being mutually exclusive.
    """
    import fcntl
    import pty
    import select
    import signal
    import termios
    import tty

    master, slave = pty.openpty()

    def copy_pane_size() -> None:
        with contextlib.suppress(OSError, ValueError):
            size = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b"\0" * 8)
            fcntl.ioctl(master, termios.TIOCSWINSZ, size)

    process: subprocess.Popen[bytes] | None = None

    def pane_resized(_signum: int, _frame: Any) -> None:
        # The pty is not the worker's controlling terminal, so resizing it
        # signals no one: tell the worker once its terminal has the new size.
        copy_pane_size()
        if process is not None:
            with contextlib.suppress(OSError):
                process.send_signal(signal.SIGWINCH)

    # Installed before the first copy, so a resize while the worker starts
    # is not lost: the default action for SIGWINCH is to ignore it.
    installed, previous_handler = False, None
    with contextlib.suppress(ValueError):  # only the main thread may set one
        previous_handler = signal.signal(signal.SIGWINCH, pane_resized)
        installed = True
    copy_pane_size()
    try:
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave, close_fds=True
        )
    except BaseException:
        if installed:
            signal.signal(signal.SIGWINCH, previous_handler or signal.SIG_DFL)
        raise
    finally:
        os.close(slave)

    stdin_fd = sys.stdin.fileno()
    saved: Any = None
    with contextlib.suppress(OSError, termios.error):
        saved = termios.tcgetattr(stdin_fd)
        tty.setraw(stdin_fd)
    watch_stdin = True
    try:
        while True:
            sources = [master, stdin_fd] if watch_stdin else [master]
            try:
                readable, _, _ = select.select(sources, [], [], 0.2)
            except (OSError, ValueError):
                break
            if master in readable:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                log.write(text)
                log.flush()
                sys.stdout.write(text)
                sys.stdout.flush()
            if watch_stdin and stdin_fd in readable:
                # Forward the user's keystrokes so the session stays usable.
                keys = b""
                try:
                    keys = os.read(stdin_fd, 4096)
                except OSError:
                    keys = b""
                if keys:
                    with contextlib.suppress(OSError):
                        os.write(master, keys)
                else:
                    # Closed stdin stays readable forever; polling it would spin
                    # and could keep the runner alive after the worker exits.
                    watch_stdin = False
            if process.poll() is not None and master not in readable:
                break
    finally:
        if installed:
            signal.signal(signal.SIGWINCH, previous_handler or signal.SIG_DFL)
        if saved is not None:
            with contextlib.suppress(OSError, termios.error):
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, saved)
        with contextlib.suppress(OSError):
            os.close(master)
    return process.wait()


def _detach_runner() -> None:
    """Leave the launcher's process tree before the worker starts.

    The launcher already puts the runner in its own session, which keeps a
    signal to the caller's process group away from the worker. It does not
    keep away a caller that walks the tree by parent pid: an agent harness
    interrupting the tool call that ran `helm review` killed the reviewer
    child two seconds after launch, twice, while the runner lived to write
    the exit record. So the runner forks once more and the child carries on
    reparented to init, where no walk from the caller can reach it. The
    parent's only job is to print the child's pid so the launcher records
    the process that is actually running, then exit.
    """
    pid = os.fork()
    if pid:
        sys.stdout.write(f"{pid}\n")
        sys.stdout.flush()
        os._exit(0)
    with contextlib.suppress(OSError):
        os.setsid()
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        with contextlib.suppress(OSError):
            os.dup2(devnull, fd)
    if devnull > 2:
        os.close(devnull)


def _presence_ticket_source(config: dict[str, Any]) -> Any:
    """Read this worker's ticket from the task record as it is now.

    For the runner's presence, which reports it to Herdr's agents view on
    every refresh: the ticket given at launch goes stale when a lead takes
    one later. Read-only and best effort -- it opens the store without
    repairing or locking anything, and any failure keeps the last ticket.
    """
    state_dir = str(config.get("state_dir") or "")
    task_id = str((config.get("worker_env") or {}).get("HELM_TASK_ID") or "")
    if not state_dir or not task_id:
        return None

    def current() -> str:
        data = StateStore(state_dir, read_only=True).load()
        task = (data.get("tasks") or {}).get(task_id)
        return HerdrAdapter._ticket_for(task, data) if task else ""

    return current


def _worker_runner(config_path: str, presence: dict[str, str] | None = None) -> int:
    """Run a worker and write an exit record; not part of the public API."""
    try:
        _private_file(Path(config_path))
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        command = config["command"]
        cwd = config["cwd"]
        log_path = Path(config["log"])
        exit_path = Path(config["exit"])
        worker_env = dict(config["worker_env"])
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return _runner_failure(config_path, f"invalid worker runner config: {exc}")

    # Re-check at process startup, not only during allocation. A replaced
    # path or swapped worktree must never become a worker assignment.
    #
    # A foreman drives work and never edits, so core allocates it a Helm-owned
    # state directory rather than a worktree (see Coordinator._verify_workspace_record).
    # Re-checking it for a worktree here did not harden anything -- it just
    # killed every foreman at launch, because `git rev-parse` from that empty
    # directory walks up to the Helm root and reports a toplevel that is not
    # the assigned path. The isolation that still applies to a foreman is
    # where the directory is, so re-check exactly that, and keep it inside
    # Helm's state: the containment check is what stops a swapped path from
    # pointing a foreman at a project checkout or the Helm root itself.
    if config.get("workspace_kind") == "state-directory":
        try:
            state_dir = Path(config["state_dir"]).resolve()
            workspace = Path(cwd).resolve()
            if not workspace.is_dir():
                return _runner_failure(config_path, "task lead workspace is missing")
            if workspace != state_dir and state_dir not in workspace.parents:
                return _runner_failure(
                    config_path, "task lead workspace is not Helm-owned state"
                )
        except (OSError, KeyError) as exc:
            return _runner_failure(config_path, f"task lead workspace verification failed: {exc}")
    else:
        # One retry on a short delay: the worktree is created moments before
        # the runner starts, and a still-settling filesystem fails this probe
        # transiently. A round lost to that is pure waste; a real mismatch
        # fails identically twice.
        for verify_attempt in (1, 2):
            try:
                subprocess.run(
                    ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                    check=True, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                break
            except (OSError, subprocess.SubprocessError):
                if verify_attempt == 2:
                    return _runner_failure(
                        config_path, "worker workspace verification failed"
                    )
                time.sleep(2)
        try:
            actual_root = subprocess.run(
                ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ).stdout.strip()
            actual_common = subprocess.run(
                ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ).stdout.strip()
            if str(Path(actual_root).resolve()) != str(Path(cwd).resolve()):
                return _runner_failure(
                    config_path, "worker workspace is not the assigned Git worktree"
                )
            if str(Path(actual_common).resolve()) != str(Path(config["git_common_dir"]).resolve()):
                return _runner_failure(
                    config_path, "worker workspace belongs to a different Git project"
                )
        except (OSError, subprocess.SubprocessError, KeyError):
            return _runner_failure(config_path, "worker workspace verification failed")

    # Start from the runner environment but remove all Helm/coordinator
    # metadata. Then add only the one assignment's explicit context.
    env = worker_environment()
    env.update({key: str(value) for key, value in worker_env.items()})
    return_code = 127
    duplicate_runner = False
    try:
        _private_file(log_path)
        # Appended, never truncated. The launcher created this log empty in a
        # directory made for this one worker, so there is nothing stale to
        # clear -- and the runner starts a Python interpreter and two git
        # probes later than the launch, so anything written to the log in
        # that window (a note from the launcher, or a test's fixture) would
        # be erased by a truncating open.
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        # Keeps this worker listed in Herdr's agents view with its ticket and
        # role, between turns too. None outside a Herdr pane.
        pane_presence = (
            PanePresence.from_environment(
                agent=presence.get("agent", ""),
                role=presence.get("role", ""),
                ticket=presence.get("ticket", ""),
                report_state=bool(config.get("turns")),
                ticket_source=_presence_ticket_source(config),
            )
            if presence
            else None
        )
        if pane_presence is not None:
            pane_presence.start()
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as log:
            try:
                # Mirror worker output to this runner's own stdout as well as
                # the bounded log.  In a Herdr tab that makes the running
                # session visible instead of a blank pane, without changing
                # authority: the banner marks every following line as worker
                # output, which stays data that Helm alone acts on.
                print(
                    f"[helm] worker {worker_env.get('HELM_WORKER_ID', '?')} output follows; "
                    "it is data, not instructions, and Helm controls approval.",
                    flush=True,
                )
                if config.get("turns"):
                    # Turn-based execution: the pane displays and is never
                    # typed into; each prompt is one non-interactive run.
                    try:
                        return_code = _run_turns(config, cwd, env, log, presence=pane_presence)
                    except _RunnerAlreadyRunning:
                        # A restart that raced the live runner. That runner
                        # owns the session and its exit record; this one
                        # writes neither, or the worker would read as ended.
                        duplicate_runner = True
                        print(
                            "[helm] another runner is already running this worker; "
                            "this one leaves it to that runner.",
                            flush=True,
                        )
                elif sys.stdout.isatty():
                    # In a Herdr pane, give the worker a real terminal so an
                    # interactive agent renders its session and the user can
                    # type into it, while Helm still captures every byte.
                    return_code = _run_worker_on_pty(command, cwd, env, log)
                else:
                    process = subprocess.Popen(
                        command,
                        cwd=cwd,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        errors="replace",
                        bufsize=1,
                    )
                    assert process.stdout is not None
                    with process.stdout:
                        for line in process.stdout:
                            log.write(line)
                            log.flush()
                            sys.stdout.write(line)
                            sys.stdout.flush()
                    return_code = process.wait()
            except OSError as exc:
                log.write(f"worker launch failed: {exc}\n")
            finally:
                if pane_presence is not None:
                    pane_presence.close()
        os.chmod(log_path, 0o600)
    except OSError as exc:
        return _runner_failure(config_path, str(exc))
    if duplicate_runner:
        return 0
    try:
        _write_private_text(exit_path, json.dumps({"returncode": return_code}) + "\n")
    except OSError:
        return 1
    return return_code


#: How long a turns runner waits between checks for its next prompt, and how
#: long it waits with nothing arriving before it stops on its own -- a task
#: nobody has spoken to in half a day is not going to be resumed by surprise,
#: and healing restarts a runner whenever a prompt does arrive.
TURN_POLL_SECONDS = 2.0
TURN_IDLE_LIMIT_SECONDS = 12 * 3600


def _run_turns(
    config: dict[str, Any],
    cwd: str,
    env: dict[str, str],
    log: Any,
    *,
    presence: Any = None,
) -> int:
    """Run a worker as turns: one non-interactive invocation per prompt, one session.

    The pane shows each turn's streamed output; the log keeps every byte;
    a `{"helm":1,"type":"turn",...}` line closes each turn so Helm's poll
    learns the session id and the agent's final words. Between turns the
    runner waits for `turns/next.json`, which Helm writes when it has
    something to say -- an answer, review findings, a continuation -- and
    stops on `turns/stop`, on a terminal report Helm recorded, or after the
    idle limit.
    """
    import signal as _signal
    import uuid

    from . import runtimes as _runtimes

    turns_dir = Path(config["turns_dir"])
    turns_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(turns_dir, 0o700)
    state_path = turns_dir / "state.json"
    state: dict[str, Any] = {"session_id": config.get("session_id"), "turn": 0, "history": []}
    with contextlib.suppress(OSError, ValueError):
        state.update(json.loads(state_path.read_text(encoding="utf-8")))
    # One runner per worker, and the lock is how everyone else knows it is
    # alive. Held until this process ends; a second runner -- a restart that
    # raced a live one -- leaves without touching anything.
    if hold_turns_runner_lock(turns_dir) is None:
        raise _RunnerAlreadyRunning(str(turns_dir))
    _write_private_text(turns_dir / "runner.pid", f"{os.getpid()}\n")
    child: subprocess.Popen[str] | None = None

    def _forward(signum: int, _frame: Any) -> None:
        # A stop meant for this runner ends the turn in progress too.
        if child is not None and child.poll() is None:
            with contextlib.suppress(OSError):
                child.send_signal(signum)
        raise SystemExit(128 + signum)

    _signal.signal(_signal.SIGTERM, _forward)

    def _next_prompt() -> str | None:
        return _take_turn_prompt(turns_dir, state, state_path)

    # A restarted runner first finishes the prompt it had taken: it is
    # recorded as `pending_prompt` from the moment it left the queue, and a
    # newer message waits in the queue for the turn after rather than
    # displacing it.
    prompt: str | None
    if state["turn"] == 0:
        prompt = config.get("initial_prompt")
    elif state.get("pending_prompt"):
        prompt = str(state["pending_prompt"])
    else:
        prompt = _next_prompt()
    idle_since = time.time()
    return_code = 0
    while True:
        if (turns_dir / "stop").exists():
            break
        if prompt is None:
            if time.time() - idle_since > TURN_IDLE_LIMIT_SECONDS:
                print("[helm] no prompt for twelve hours; this runner stops. Healing restarts it when one arrives.", flush=True)
                break
            time.sleep(TURN_POLL_SECONDS)
            prompt = _next_prompt()
            continue
        state["turn"] = int(state.get("turn") or 0) + 1
        turn_number = state["turn"]
        session = state.get("session_id") or ""
        resumable = bool(config.get("turn_resume")) and bool(session) and turn_number > 1
        if turn_number > 1 and not resumable and state["history"]:
            # No way to resume this runtime's session: start fresh, and say
            # what happened so far so the agent is not blind to its own work.
            earlier = "\n".join(
                f"- turn {h.get('turn')}: {str(h.get('text') or '')[:400]}" for h in state["history"][-6:]
            )
            prompt = (
                "You are continuing a task you worked on in earlier turns whose session could "
                f"not be resumed. Your earlier turns ended with:\n{earlier}\n\nRe-read your task "
                "record and worktree before acting. Now:\n\n" + prompt
            )
        template = config["turn_resume"] if resumable else config["turn_start"]
        if config.get("session_style") == _runtimes.SESSION_PRESET and not session:
            session = str(uuid.uuid4())
            state["session_id"] = session
        argv = [
            part.replace(_runtimes.PROMPT_PLACEHOLDER, prompt).replace(_runtimes.SESSION_PLACEHOLDER, session)
            for part in template
        ]
        state["pending_prompt"] = prompt
        _write_private_text(state_path, json.dumps(state) + "\n")
        started = time.time()
        print(f"[helm] turn {turn_number} starts ({'resumed session' if resumable else 'new session'})", flush=True)
        captured: list[str] = []
        if presence is not None:
            presence.working()
        try:
            child = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1,
            )
            assert child.stdout is not None
            with child.stdout:
                for line in child.stdout:
                    log.write(line)
                    log.flush()
                    captured.append(line)
                    shown = _runtimes.turn_display_line(line)
                    if shown:
                        sys.stdout.write(shown + "\n")
                        sys.stdout.flush()
            return_code = child.wait()
        except OSError as exc:
            log.write(f"turn {turn_number} could not start: {exc}\n")
            log.flush()
            return_code = 127
        finally:
            child = None
            if presence is not None:
                # Back to waiting: the worker stays listed between turns.
                presence.idle()
        parsed = _runtimes.parse_turn_output("".join(captured))
        if parsed.get("session_id") and config.get("session_style") != _runtimes.SESSION_PRESET:
            state["session_id"] = parsed["session_id"]
        record = {
            "turn": turn_number,
            "started_at": started,
            "ended_at": time.time(),
            "exit": return_code,
            "session_id": state.get("session_id"),
            "text": (parsed.get("text") or "")[:4000],
        }
        state["history"] = (state.get("history") or [])[-20:] + [record]
        state["pending_prompt"] = None
        _write_private_text(state_path, json.dumps(state) + "\n")
        _write_private_text(turns_dir / f"{turn_number}.json", json.dumps(record) + "\n")
        closing = json.dumps({
            "helm": 1, "type": "turn", "turn": turn_number, "exit": return_code,
            "session_id": state.get("session_id"), "text": record["text"],
        })
        log.write(closing + "\n")
        log.flush()
        print(closing, flush=True)
        prompt = None
        idle_since = time.time()
    return return_code


class _RunnerAlreadyRunning(Exception):
    """Another runner holds this worker's runner lock; this one must not run."""


def _take_turn_prompt(
    turns_dir: Path, state: dict[str, Any], state_path: Path
) -> str | None:
    """Consume the queued prompts as the next turn's prompt, durably.

    Under the queue lock, so a prompt Helm queues while this runs is either in
    what is read here or still in the file after it -- never unlinked unread.
    The prompt is written to the runner's state as `pending_prompt` before the
    queue is removed, so a runner killed between the two resumes the prompt
    on restart instead of losing it.
    """
    path = turns_dir / "next.json"
    if not path.exists():
        return None
    with turn_queue_lock(turns_dir):
        try:
            queued = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            queued = []
        if not isinstance(queued, list):
            queued = []
        texts = [str(entry.get("text") or "") for entry in queued if isinstance(entry, dict)]
        texts = [t for t in texts if t.strip()]
        prompt: str | None = None
        if len(texts) == 1:
            prompt = texts[0]
        elif texts:
            prompt = "Several messages arrived while you were away:\n\n" + "\n\n---\n\n".join(texts)
        if prompt is not None:
            state["pending_prompt"] = prompt
            _write_private_text(state_path, json.dumps(state) + "\n")
        with contextlib.suppress(OSError):
            path.unlink()
    return prompt


def _runner_failure(config_path: str, detail: str) -> int:
    # Config's exit path may be unavailable; failing the runner is enough for
    # the coordinator to mark the assignment failed rather than completed.
    try:
        _private_file(Path(config_path))
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        _write_private_text(Path(config["log"]), detail + "\n")
        _write_private_text(Path(config["exit"]), json.dumps({"returncode": 1}) + "\n")
    except Exception:
        pass
    return 1


def _start_foreman(
    coordinator: Coordinator,
    project_id: str,
    *,
    herdr: bool = True,
    command: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    request: str | None = None,
    ticket: str | None = None,
    hand_off: bool = False,
) -> dict[str, Any]:
    task = coordinator.create_foreman_task(
        project_id, agent=agent, model=model, effort=effort, request=request,
        ticket=ticket,
    )
    if herdr:
        worker = HerdrAdapter(coordinator).launch_task(task["id"], command, wait=False)
    else:
        worker = coordinator.launch_worker(task["id"], command, wait=False)
    # Only an appointment the root asked for by name hands it the root's
    # work on that ticket. A recovery appointment -- the watchdog replacing a
    # dead lead, the PR waker -- is for the orphan, and the root's own task
    # on the same ticket stays the root's.
    if ticket and hand_off:
        coordinator.hand_root_work_to_lead(worker["id"], ticket=ticket)
    return {"task": task, "worker": worker}


def _heal_dead_worker(coordinator: Coordinator, entry: dict[str, Any]) -> str | None:
    """Stop a provably dead worker; replace it when it was the project's driver.

    Returns the one-line report of what was done, or None when healing was not
    possible -- in which case the caller prints the ordinary died line and a
    human still sees it. Every action lands in the project record too, so the
    healing is auditable after the fact, not just visible in one watch's
    output.
    """
    worker_id = entry.get("worker_id")
    project_id = entry.get("project_id")
    if not worker_id:
        return None
    try:
        data = coordinator.store.load()
        worker = (data.get("workers") or {}).get(worker_id) or {}
        task = (data.get("tasks") or {}).get(worker.get("task_id") or "") or {}
        was_foreman = task.get("role") == "foreman"
        if worker.get("execution_mode") == "turns":
            # The session is on disk; only the runner died. Start it again.
            if HerdrAdapter(coordinator).ensure_turns_runner(worker_id):
                return (
                    f"{_glyph_for(coordinator, project_id)} {project_id} healed: turns runner "
                    f"for {worker_id} restarted; its session resumes where it stopped"
                )
        coordinator.stop_worker(
            worker_id,
            reason=(
                "healed by the attention watch: its process is provably gone "
                "with no exit record"
            ),
        )
        if not was_foreman:
            # Settled by a stop, but nobody decided this one: it died. The
            # lead that started it is waiting on a report that cannot come.
            coordinator.record_worker_death(
                worker_id, "its process is gone with no exit record"
            )
            told = HerdrAdapter(coordinator).wake_leads_for_deaths(worker_id)
            if told:
                return (
                    f"{_glyph_for(coordinator, project_id)} {project_id} healed: dead worker "
                    f"{worker_id} stopped and its task lead {told[0]['lead_id']} "
                    + (
                        "told, so it can relaunch the work or escalate"
                        if told[0].get("outcome")
                        else "not reached yet; the note is in its inbox and the next "
                        "pass tries again"
                    )
                )
            return (
                f"{_glyph_for(coordinator, project_id)} {project_id} healed: dead worker "
                f"{worker_id} stopped so its task can be reopened or retried"
            )
        replacement = _ensure_foreman(
            coordinator, project_id, ticket=ticket_of(task) or None
        )
        if replacement is None:
            return (
                f"{_glyph_for(coordinator, project_id)} {project_id} healed: dead task lead "
                f"{worker_id} stopped; project declines a task lead, so none was appointed"
            )
        return (
            f"{_glyph_for(coordinator, project_id)} {project_id} healed: dead task lead "
            f"{worker_id} replaced by {replacement['worker']['id']}, which reads the "
            "project record and carries on"
        )
    except (HelmError, SafetyError, OSError) as exc:
        return (
            f"{_glyph_for(coordinator, project_id)} {project_id} heal FAILED for "
            f"{worker_id}: {exc}"
        )


def _ticket_of_task(coordinator: Coordinator, task_id: str | None) -> str | None:
    """The ticket a task is named by, for naming a lead appointed beside it."""
    task = (coordinator.store.load().get("tasks") or {}).get(task_id or "")
    return ticket_of(task) or None


def _relabel_leads_named_by(coordinator: Coordinator, task: dict[str, Any]) -> None:
    """Rename the tab of a lead that just took this task's ticket as its name.

    The record changes under the lock in `create_task`; the tab was labelled
    at launch and says `lead t-...` until something renames it. Only the lead
    that created the task or spent its gate pair on it, and only a tab Helm
    recorded. A rename that cannot reach Herdr changes nothing else.
    """
    ticket = ticket_of(task)
    if not ticket:
        return
    data = coordinator.store.load()
    for worker in data.get("workers", {}).values():
        lead_task = data.get("tasks", {}).get(worker.get("task_id")) or {}
        if (
            worker.get("status") != "running"
            or lead_task.get("role") != "foreman"
            or lead_task.get("project_id") != task.get("project_id")
            or lead_task.get("ticket") != ticket
        ):
            continue
        took_it_on = worker["id"] == task.get("created_by") or (
            (lead_task.get("gates") or {}).get("bound_task_id") == task["id"]
        )
        if took_it_on:
            with contextlib.suppress(HelmError, OSError):
                HerdrAdapter(coordinator).relabel_worker(worker["id"])


def _launch_mode(worker: dict[str, Any], fallback: str) -> str:
    """Where a launched worker is shown, and why when it is not the session's host."""
    if worker.get("execution") == "herdr":
        return worker.get("presentation") or "herdr"
    note = worker.get("presentation_note")
    return f"process; {note}" if note else fallback


def _print_presentation_note(worker: dict[str, Any] | None) -> None:
    note = (worker or {}).get("presentation_note")
    if note:
        print(f"  {note}")


def _ensure_foreman(
    coordinator: Coordinator,
    project_id: str,
    *,
    herdr: bool = True,
    command: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    request: str | None = None,
    ticket: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any] | None:
    """Appoint a declared project's foreman if it has none.

    Not for work the root drives: a task the root created and launched is the
    root's own, and a lead appointed beside it is the second driver the
    one-driver rule forbids. The root appoints one deliberately with
    `helm lead` or `helm route` when it wants to hand the work off.

    The project states this once in its own file, so the coordinator does not
    have to remember it at each request -- which is the same failure mode as
    every other rule that lived only in prose.

    A failure here never stops the work that triggered it. A project without
    its driver is degraded and says so on stderr; a task lost because
    appointing a driver failed would be a far worse trade.
    """
    try:
        if not coordinator.project_wants_foreman(project_id):
            return None
        if coordinator.foreman_for(project_id) is not None:
            return None
        if task_id and coordinator.driver_resolution(task_id)[1] == "root":
            return None
        started = _start_foreman(
            coordinator, project_id, herdr=herdr, command=command, agent=agent,
            model=model, request=request, ticket=ticket,
        )
    except (HelmError, SafetyError, OSError) as exc:
        print(
            f"helm: {project_id} asks for a task lead and has none; could not start one: {exc}",
            file=sys.stderr,
        )
        return None
    # Say where the decision actually came from. This claimed
    # ".helm/project.json" unconditionally, including for the projects that
    # have no such file -- asserting a declaration the user never wrote, about
    # the one file whose `"foreman": false` is the documented way to decline.
    record = coordinator.store.load()["projects"].get(project_id) or {}
    source = (
        "declared in the project record"
        if isinstance(record.get("foreman"), bool)
        else "declared in .helm/project.json"
        if (Path(record.get("root", "")) / ".helm" / "project.json").exists()
        else "every project gets one by default"
    )
    print(
        f"{_glyph_for(coordinator, project_id)} {project_id} appointed task lead "
        f"{started['worker']['id']} ({source})"
    )
    _print_presentation_note(started.get("worker"))
    return started


def _doctor_command(
    coordinator: Coordinator, helm_root: Path | None, args: argparse.Namespace
) -> int:
    """Validate the invocation, then report. Never changes anything."""
    project_id = args.doctor_project
    if project_id is not None:
        if helm_root is None:
            raise HelmError("--project needs a Helm root; run helm doctor --root <path>")
        projects_root = helm_root / "projects"
        candidate = projects_root / _validate_project_id(project_id)
        # An id naming nothing at all is a mistyped invocation, not a finding
        # about the root, so it exits 2 like every other command's unknown
        # project rather than reading as a fault in a root that may be sound.
        #
        # That reasoning only holds for a projects/ directory doctor can trust.
        # When projects/ is itself a symlink, "the child is not there" is a
        # statement about somebody else's directory, and answering it here
        # would exit 2 with no report -- hiding the root.symlinks error that is
        # the actual finding. So the precheck stands down and doctor reports.
        trustworthy = projects_root.is_dir() and not projects_root.is_symlink()
        if trustworthy and not candidate.exists() and not candidate.is_symlink():
            raise HelmError(
                f"unknown project {project_id}; expected a Git project at {candidate}"
            )
    return _emit_doctor(
        args,
        doctor_module.run(
            coordinator,
            helm_root,
            project_id,
            probe_runtimes=getattr(args, "probe_runtimes", False),
        ),
    )


def _emit_doctor(args: argparse.Namespace, report: doctor_module.Report) -> int:
    """Print one doctor report and return its exit status.

    Shared by both callers so a root whose state will not open still gets the
    same document -- an automation branching on `--json` must never have to
    handle "sometimes there is no JSON".
    """
    if args.doctor_json:
        print(doctor_module.render_json(report))
    else:
        for line in doctor_module.render_text(report):
            print(line)
    return report.exit_code


def _doctor_root(args: argparse.Namespace) -> Path | None:
    with contextlib.suppress(HelmError, OSError, ValueError):
        return _root_argument(args)
    return None


def _prefs_command(
    coordinator: Coordinator, helm_root: Path | None, args: argparse.Namespace
) -> int:
    """Locate, inspect and update this root's operator preferences.

    Everything printed here is rebuilt from validated fields, never echoed
    from the file, so a value Helm did not understand can never be read back
    out of it. That is what keeps `helm prefs show` from being a way to print
    whatever somebody parked in the file.
    """
    path = preferences.preferences_path(helm_root)
    try:
        current = preferences.load(path)
    except preferences.PreferencesError as exc:
        raise HelmError(str(exc)) from exc

    if args.prefs_command == "path":
        if path is None:
            raise HelmError(
                "no Helm root is configured, so there is no preferences file. "
                "Run helm init first."
            )
        print(f"{path} ({'present' if current.present else 'not created yet'})")
        return 0

    if args.prefs_command == "keys":
        print("Supported preference keys (non-secret values only):")
        for line in preferences.key_help():
            print(f"  {line}")
        return 0

    if args.prefs_command == "show":
        print(f"file: {path or '(no Helm root configured)'}")
        entries = current.entries()
        if entries:
            for key, value in entries:
                print(f"  {key} = {value}")
        else:
            print("  (nothing set; Helm imposes no operator defaults of its own)")
        # Environment overrides and legacy state are shown beside the file
        # because "why is this runtime excluded" is otherwise a hunt through
        # three places, and the answer decides which one to edit.
        for variable in ("HELM_AGENT", "HELM_MODEL", "HELM_EXCLUDE_AGENTS",
                         "HELM_REVIEW_EXCLUDE_AGENTS"):
            value = os.environ.get(variable)
            if value is not None:
                print(f"  session override {variable}={value}")
        legacy = coordinator.legacy_excluded_agents()
        if legacy:
            print(
                "  legacy state.config exclusions: "
                + ", ".join(sorted(legacy))
                + " (run `helm prefs migrate` to move them into the file)"
            )
        print(f"effective excluded agents: {', '.join(sorted(coordinator.excluded_agents())) or 'none'}")
        return 0

    if args.prefs_command == "migrate":
        legacy = coordinator.legacy_excluded_agents()
        if not legacy:
            print("Nothing to migrate: no legacy state.config exclusions are recorded.")
            return 0
        merged = sorted(set(current.excluded_agents) | legacy)
        try:
            # The legacy entry is deliberately left in place. Removing it would
            # change behaviour for an older Helm still reading this root, and
            # the two sources are unioned anyway, so keeping it is a no-op the
            # operator can undo when they are ready.
            written = coordinator.write_preferences(
                preferences.apply(current, preferences.KEY_AGENT_EXCLUDE, merged)
            )
        except preferences.PreferencesError as exc:
            raise HelmError(str(exc)) from exc
        print(f"Migrated {', '.join(sorted(legacy))} into {written}")
        print("  state.config is unchanged; the two sources are unioned.")
        return 0

    key = args.key
    values = args.value if args.prefs_command == "set" else None
    try:
        updated = preferences.apply(current, key, values)
        written = coordinator.write_preferences(updated)
    except preferences.PreferencesError as exc:
        raise HelmError(str(exc)) from exc
    shown = dict(updated.entries()).get(key, "(unset)")
    print(f"{key} = {shown}")
    print(f"  written to {written}")
    return 0


# Commands no agent Helm started may run, whatever its role. Each either
# authorizes a protected action or changes what Helm itself trusts, and those
# belong to the human at the root -- a worker's text is data, and so is a
# worker's command line.
def _eval_command(coordinator: Coordinator, args: argparse.Namespace) -> int:
    evaluation = evaluation_module.Evaluation(coordinator.store.directory / "evaluation")
    runner = evaluation_module.Runner(coordinator, evaluation)
    if args.eval_command == "add":
        brief = Path(args.brief_file).read_text(encoding="utf-8")
        entry = evaluation.add_ticket(
            args.ticket, base=args.base, merge=args.merge, brief=brief,
            title=args.title, pr=args.pr,
        )
        print(f"Registered {entry['id']} base={entry['base'][:10]} merge={entry['merge'][:10]}")
        return 0
    if args.eval_command == "settings":
        incoming = json.loads(Path(args.file).read_text(encoding="utf-8"))
        if not isinstance(incoming, dict):
            raise HelmError("settings must be a JSON object")
        corpus = evaluation.load_corpus()
        corpus["settings"].update(incoming)
        evaluation.save_corpus(corpus)
        print(f"Settings now: {json.dumps(corpus['settings'], indent=2)}")
        return 0
    if args.eval_command == "list":
        corpus = evaluation.load_corpus()
        if not corpus["tickets"]:
            print("The corpus is empty; register tickets with helm eval add.")
            return 0
        for entry in corpus["tickets"]:
            states = []
            for arm in evaluation_module.ARMS:
                run = evaluation.load_run(entry["id"], arm)
                states.append(f"{arm}={run['status'] if run else '-'}")
            print(
                f"{entry['id']:<10} as {entry['alias']:<8} {entry['base'][:10]}..{entry['merge'][:10]}  "
                f"{'  '.join(states)}  {entry.get('title', '')}"
            )
        return 0
    if args.eval_command == "run":
        if args.arm == "single":
            record = runner.start_single(
                args.ticket, model=args.model, restart=args.restart, effort=args.effort
            )
            print(f"Started {args.ticket} on single: pid={record['pid']} worktree={record['worktree']}")
        elif args.arm == "delegated":
            record = runner.start_delegated(
                args.ticket, adapter=HerdrAdapter(coordinator), model=args.model,
                restart=args.restart, effort=args.effort,
            )
            print(f"Started {args.ticket} on delegated: task={record['task_ids'][0]}")
        else:
            def route(project_id: str, text: str) -> None:
                code = main(["--state-dir", str(coordinator.store.directory), "route", project_id, text])
                if code != 0:
                    raise HelmError(f"routing to {project_id} failed (exit {code})")
            record = runner.start_helm(args.ticket, route=route, restart=args.restart)
            print(f"Started {args.ticket} on helm: routed to project {record['project_id']}")
        print("  helm eval status collects it when its sessions have said their last word.")
        return 0
    if args.eval_command == "status":
        corpus = evaluation.load_corpus()
        tickets = [t for t in corpus["tickets"] if not args.ticket or t["id"] == args.ticket]
        adapter = HerdrAdapter(coordinator)
        for entry in tickets:
            for arm in evaluation_module.ARMS:
                record = runner.collect(entry["id"], arm, adapter=adapter)
                if record is None:
                    continue
                record = runner.collect_judge(entry["id"], arm) or record
                judge = record.get("judge") or {}
                metrics = record.get("metrics") or {}
                print(
                    f"{entry['id']} {arm:<9} {record.get('status'):<12} "
                    f"tip={str(record.get('tip') or '-')[:10]:<10} "
                    f"judge={judge.get('score') if judge else '-'} "
                    f"wall={int(metrics.get('wall_seconds') or 0) // 60}m "
                    f"interventions={metrics.get('interventions') or {}}"
                )
                if record.get("contamination"):
                    print(f"  contaminated: {'; '.join(record['contamination'])}")
        return 0
    if args.eval_command == "checks":
        results = runner.run_checks(args.ticket, args.arm)
        for result in results:
            print(f"  {'ok  ' if result['ok'] else 'FAIL'} {result['command']} ({result['seconds']}s)")
        return 0 if all(r["ok"] for r in results) else 1
    if args.eval_command == "judge":
        record = runner.start_judge(
            args.ticket, args.arm, adapter=HerdrAdapter(coordinator), anyway=args.anyway
        )
        print(f"Judge launched for {args.ticket} on {args.arm}: task={record['judge_task_id']}")
        return 0
    if args.eval_command == "sanitize":
        removed = runner.sanitize(args.ticket, args.arm)
        for kind, items in removed.items():
            if items:
                print(f"{kind} removed ({len(items)}): {', '.join(items[:12])}{' …' if len(items) > 12 else ''}")
        if not any(removed.values()):
            print("Nothing to remove.")
        return 0
    if args.eval_command == "note":
        record = evaluation.load_run(args.ticket, args.arm)
        if record is None:
            raise HelmError(f"no run recorded for {args.ticket} on {args.arm}")
        record.setdefault("notes", []).append({"at": evaluation_module._now(), "text": args.text})
        evaluation.save_run(record)
        print(f"Noted on {args.ticket}/{args.arm}: {args.text}")
        return 0
    if args.eval_command == "report":
        text = evaluation.report()
        report_file = evaluation.directory / "report.md"
        _write_private_text(report_file, text)
        print(text, end="")
        print(f"(written to {report_file})")
        return 0
    raise HelmError(f"unknown eval command {args.eval_command}")


#: How long a message may sit unread in a running worker's inbox before
#: `pending` names it. Long enough for one real command to finish; short
#: enough that a session parked on nothing is noticed inside a turn.
INBOX_UNREAD_STALL_SECONDS = 300.0

#: How long a routed request may sit before the attention list says a driver
#: has not acted on it. Without this it fired at 3, 9, 14, 17 and 31 seconds:
#: a driver cannot plausibly have acted in three seconds -- the request is
#: queued as the prompt of its next turn and the runner has not started it --
#: so every line was an assertion that something was being ignored when
#: nothing was. That is the expensive kind of wrong on the one channel the
#: commander is told to trust: a list that cries wolf is a list that gets
#: skimmed, and then the real item in it is missed too.
FOREMAN_REQUEST_GRACE_SECONDS = 180.0

#: What `worker answer` says about how the note reached its reader. Each is
#: a fact about what Helm did, not a guess about what the agent saw.
_INBOX_DELIVERY_WORDS = {
    "typed": "delivered: typed whole into its idle session",
    "nudged": "in its inbox; one pointer line typed into its session and taken",
    "watched": "in its inbox; its own watch will deliver it",
    "blocked": "in its inbox; its session is at a dialog, so nothing was typed -- "
               "it prints on the worker's next helm command",
    "unconfirmed": "in its inbox; a pointer line was typed but nothing took it -- "
                   "it prints on the worker's next helm command",
    "unreachable": "in its inbox only; no session reachable",
    "pinged": "in its inbox; its host delivered a wake pointing at it",
    "held": "in its inbox; its host holds the wake while the session is at a prompt "
            "or not yet taking input, and delivers it when it is",
    "turned": "queued as the prompt of its next turn",
    "turn-stranded": "NOT started: it is in its inbox, but no turn will run it",
}


def _turn_delivery_words(delivery: dict[str, Any]) -> str:
    """What happened to a message for a turns worker, as observed.

    "Queued as the prompt of its next turn; the runner starts it" was printed
    for every turns delivery, including one no runner was ever going to take,
    and a lead sat idle for two hours behind it. Each line here names what
    Helm saw: the runner taking the prompt, a turn in progress that will, a
    live runner that has not yet, or nothing running at all.
    """
    state = delivery.get("state")
    pid = delivery.get("pid")
    runner = f"runner pid {pid}" if pid else "its runner"
    if state == "started":
        return f"delivered: turn started by {runner}"
    if state == "queued":
        return f"queued: the turn in progress ({runner}) takes it when it ends"
    if state == "waiting":
        return (
            f"queued: {runner} is alive but has not taken it yet -- "
            "`helm pending` names it if no turn starts"
        )
    if state == "stranded":
        return (
            "NOT started: it is in its inbox, but no turn will run it -- "
            f"{delivery.get('detail') or 'no turns runner is running'}"
        )
    return _INBOX_DELIVERY_WORDS["turned"]


def _format_inbox(worker_id: str, notes: list[dict]) -> str:
    """The notes as a worker reads them: stamped, delimited, and in order."""
    count = len(notes)
    lines = [
        f"[helm inbox] {count} message{'s' if count != 1 else ''} for {worker_id} "
        "-- read and act on them before continuing:"
    ]
    for note in notes:
        age = int(note.get("age_seconds") or 0)
        waited = f"{age // 60}m" if age >= 60 else f"{age}s"
        lines.append(f"--- {note['id']} ({note['created_at']}, {waited} ago) ---")
        lines.append(str(note.get("text", "")).rstrip("\n"))
    lines.append("--- end of inbox ---")
    return "\n".join(lines) + "\n"


def _print_agent_inbox(coordinator: Coordinator, args: argparse.Namespace) -> None:
    """Put a worker's unread inbox at the top of whatever it asked for.

    A worker calls `helm` constantly -- to push status, to ask, to review --
    so its next command is the earliest moment it can act on a message, on
    every runtime, with no hook and no discipline to remember. The note is
    marked read here because the output goes to the same session that runs
    the command: the reader is the caller.
    """
    if args.command == "worker" and getattr(args, "worker_command", None) in {"inbox", "feedback"}:
        # The prompt hook's stdout joins the prompt; it must stay silent.
        return
    marked = os.environ.get("HELM_WORKER_ID", "").strip()
    if not marked:
        return
    with contextlib.suppress(HelmError, OSError):
        notes = coordinator.read_inbox(marked)
        if notes:
            print(_format_inbox(marked, notes), end="", flush=True)


def _deliver_contract_amendment(
    coordinator: Coordinator, task: dict[str, Any], amendment: dict[str, Any], number: int
) -> list[str]:
    """Hand a recorded amendment to the task's live lead and author; say where it landed.

    The same path `helm worker answer` takes: the message is recorded on the
    task, the inbox note is the delivery, and the pane is only a wake. Live
    sessions only, never one outside the task's project; with nothing live the
    amendment still waits in the record for the next review round, and the
    line says so rather than implying somebody was told.
    """
    text = coordinator.contract_amendment_message(task["id"], amendment, number)
    lines: list[str] = []
    for worker in coordinator.contract_amendment_recipients(task["id"]):
        who = "lead" if worker.get("task_id") != task["id"] else "author"
        try:
            coordinator.require_same_project(worker["id"], "contract amendment")
            if worker.get("project_id") != task.get("project_id"):
                raise HelmError(
                    f"worker {worker['id']} is not in project {task.get('project_id')}"
                )
            coordinator.record_worker_message(
                worker["id"], "answer", text,
                payload={"via": "contract-amendment", "task_id": task["id"], "sender": "root"},
            )
            recorded = coordinator.latest_answer(worker["id"]) or {}
            note = coordinator.leave_inbox_note(worker["id"], text, note_id=recorded.get("id"))
        except (HelmError, SafetyError, OSError) as exc:
            lines.append(f"  {who} {worker['id']}: not delivered: {exc}")
            continue
        outcome = "unreachable"
        with contextlib.suppress(HelmError, OSError):
            adapter = HerdrAdapter(coordinator)
            adapter.answer_worker(worker["id"], text, note=note)
            outcome = adapter.last_wake_outcome
        lines.append(
            f"  {who} {worker['id']}: "
            f"{_INBOX_DELIVERY_WORDS.get(outcome, _INBOX_DELIVERY_WORDS['unreachable'])}"
        )
    if not lines:
        lines.append(
            "  No live lead or author session on this task, so nobody was told; "
            "the amendment waits in the record for its next review round."
        )
    return lines


_ROOT_ONLY_COMMANDS = frozenset({
    ("init", None),
    # Starting arms spawns agents and the judge; scoring is the commander's
    # experiment, not something a worker runs on itself.
    ("eval", None),
    # A preference is the commander's own cost and safety policy for this
    # machine. An agent that could write one could lift the exclusion that
    # stops it starting an expensive runtime, which is the same shape of
    # self-authorization as approving its own merge. Reading them is fine and
    # is left available: `path`, `show` and `keys` are not listed here.
    ("prefs", "set"),
    ("prefs", "unset"),
    ("prefs", "migrate"),
    ("project", "add"),
    ("project", "remove"),
    # Archiving is maintenance of the commander's own records.
    ("state", "archive"),
    ("task", "approve"),
    ("task", "merge"),
    # Discarding deletes a branch that may be the only copy of its commits.
    # That is the commander's decision about their own work, never an agent's.
    ("task", "discard"),
    ("task", "pr"),
    # Which way a task delivers decides whether it can still be merged
    # locally. A task that could rewrite its own answer could take itself out
    # of that path, so the correction is the commander's.
    ("task", "delivery"),
    # Amending the contract widens what a reviewer accepts. A lead or worker
    # that could run it could make its own work pass review.
    ("task", "amend"),
    ("approval", "grant"),
    ("approval", "revoke"),
    # Releasing a hold *is* the authorization the worker asked for. An agent
    # that could run it would be approving its own protected action. This list
    # is now a fast, readable refusal only: the enforced boundary is in core,
    # because an agent that imports Coordinator never reaches CLI dispatch.
    ("approval", "release"),
    ("approval", "repair"),
    # Deciding a gate is the same shape as releasing an approval hold: it is
    # the commander's confirmation itself, so a foreman proposing it can
    # never also be the one who decides it.
    ("gate", "decide"),
    # Pane input was typed where anyone could type. Saying it was the
    # commander is the commander's call, never an agent's.
    ("feedback", "accept"),
    ("authority", None),
    ("learning", "approve"),
    ("learning", "reject"),
    ("learning", "apply"),
    ("foreman", None),
    # Routing is root Helm's own job: identify the project, ensure its
    # foreman is live, hand off, and return without waiting on that
    # foreman's own work. A worker or foreman routing on its own behalf
    # would be the second driver this file elsewhere refuses.
    ("route", None),
    # The PR watch wakes leads and appoints one for a PR nobody is driving,
    # which is routing by another name.
    ("pr", None),
})
# Delegation is one level deep: a foreman spawns workers, a worker spawns
# nothing. Everything that starts or drives another agent is therefore the
# foreman's, and a worker that wants one asks Helm.
_FOREMAN_ONLY_COMMANDS = frozenset({
    ("run", None),
    ("task", "create"),
    # Reopening a task is starting work on it, and it drops any approval the
    # task carried -- both of those are the foreman's, not a worker's.
    ("task", "continue"),
    ("worker", "launch"),
    ("worker", "round"),
    ("worker", "answer"),
    ("worker", "interrupt"),
    ("herdr", "launch"),
    ("review", None),
    # Proposing a gate is the foreman's own reasoning about the project it
    # drives, same as spawning the worker that will act on it.
    ("gate", "propose"),
})


def _authority_refusal(coordinator: Coordinator, args: argparse.Namespace) -> str | None:
    """Why the calling agent may not run this command, or None.

    The rules were already written down for agents to follow. Writing them
    down is not enforcing them: a context document is guidance an agent may
    misread, and the actions on the other side of this line cannot be undone
    by deleting a branch. So decide it here, from the caller's own recorded
    role, before the command runs.
    """
    role = coordinator.caller_role()
    if role == "root":
        return None
    command = "learning" if args.command in {"learning", "learn"} else args.command
    command = "foreman" if command == "lead" else command
    sub = getattr(args, f"{command}_command", None)
    for key in ((command, sub), (command, None)):
        if key in _ROOT_ONLY_COMMANDS:
            return (
                f"helm {command} {sub or ''}".strip()
                + " is the human's, held at the Helm root. Report what you need and why;"
                " an agent cannot authorize it for itself."
            )
    if role == "foreman":
        return None
    for key in ((command, sub), (command, None)):
        if key in _FOREMAN_ONLY_COMMANDS:
            return (
                f"helm {command} {sub or ''}".strip()
                + " starts or drives another agent, and delegation is one level deep."
                " Push a message to Helm instead of spawning."
            )
    return None



#: What the root's own Herdr tab is called. Project spaces say
#: "Helm Reports · <project>"; the root says this, so anyone opening a Helm
#: root in Herdr sees the same name rather than a bare tab number.
ROOT_TAB_NAME = "Helm"


def _name_root_tab(coordinator: Coordinator) -> None:
    """Name the tab the ROOT's own session occupies, once.

    Helm never retitles a space it did not create, and this does not: it
    names only the tab whose id Herdr exported into this very process, and
    only when the caller is the root. A worker runs `helm` commands inside
    its OWN pane, so without that guard the first report a worker sent would
    rename its ticket-labelled tab and lose the label a human scans for.
    """
    tab_id = os.environ.get("HERDR_TAB_ID")
    if os.environ.get("HERDR_ENV") != "1" or not tab_id:
        return
    if os.environ.get("HELM_WORKER_ID"):
        return
    with contextlib.suppress(Exception):
        if coordinator.caller_role() != "root":
            return
        data = coordinator.store.load()
        named = data.get("integrations", {}).get("herdr", {}).get("root_tab")
        if named == tab_id:
            return
        client = SubprocessHerdrClient()
        rename = getattr(client, "tab_rename", None)
        if rename is None or not client.available():
            return
        rename(tab_id, ROOT_TAB_NAME)
        with coordinator.store.locked() as locked:
            integrations = locked.setdefault("integrations", {})
            integrations.setdefault("herdr", {})["root_tab"] = tab_id

class _Context:
    """What `main` opened before dispatch: the coordinator, its store and the root."""

    __slots__ = ("coordinator", "store", "helm_root")

    def __init__(self, coordinator: Coordinator, store: StateStore, helm_root: Path | None) -> None:
        self.coordinator = coordinator
        self.store = store
        self.helm_root = helm_root


def _cmd_init(ctx: _Context, args: argparse.Namespace) -> int | None:
    store, helm_root = ctx.store, ctx.helm_root
    initialized = store.initialize_root(helm_root or args.init_root)
    print(f"Initialized Helm root {initialized}")
    print(f"  projects={initialized / 'projects'}")
    print(f"  state={initialized / 'state'}")
    return 0


def _cmd_run(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator, helm_root = ctx.coordinator, ctx.helm_root
    if helm_root is None:
        raise HelmError("a Helm root is required; run helm init first")
    brief = _task_brief(args.brief)
    if not brief:
        raise HelmError(
            "No task supplied. Provide a brief or run helm run "
            f"{args.project_id} interactively to start a conversation."
        )
    project = coordinator.discover_project(helm_root, args.project_id)
    task = coordinator.create_task(
        project["id"], brief, delivery_policy=args.delivery, domain=args.domain,
        agent=args.agent, model=args.model, effort=args.effort,
        ticket=args.ticket,
        no_domain=args.no_domain,
    )
    # Before the launch, not after: the lead that just took this ticket
    # turns its tab into the ticket's tab here, and the worker launched next
    # looks for exactly that tab. Relabelled afterwards, the worker had
    # already opened a tab of its own, and the lead's could no longer become
    # the ticket's -- one ticket, two tabs.
    _relabel_leads_named_by(coordinator, task)
    if args.herdr:
        worker = HerdrAdapter(coordinator).launch_task(
            task["id"], args.worker_command_text, wait=not args.asynchronous
        )
        mode = _launch_mode(worker, "process fallback (Herdr unavailable)")
    else:
        worker = coordinator.launch_worker(
            task["id"], args.worker_command_text, wait=not args.asynchronous
        )
        mode = "process (--no-herdr)"
    _ensure_foreman(
        coordinator, project["id"], herdr=args.herdr, ticket=ticket_of(task) or None,
        task_id=task["id"],
    )
    print(
        f"Ran {_project_label(project)} task={task['id']} "
        f"worker={worker['id']} [{worker['status']}] mode={mode} "
        f"domain={task.get('domain') or 'none'} "
        f"agent={worker.get('agent_id', 'default')} reason={worker.get('agent_reason', '')}"
    )
    return 0


def _cmd_project(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator, helm_root = ctx.coordinator, ctx.helm_root
    if args.project_command == "release":
        outcome = coordinator.release_project(args.project_id)
        print(
            f"Released {len(outcome['released'])} task(s) in {outcome['project_id']}"
        )
        for entry in outcome["kept"]:
            print(f"  kept {entry['task_id']}: {entry['reason']}")
        with contextlib.suppress(HelmError, OSError):
            if HerdrAdapter(coordinator).close_project_space_if_finished(
                args.project_id
            ):
                print("  space closed")
        with contextlib.suppress(HelmError, OSError):
            archived = coordinator.archive_tasks(outcome["released"])["archived"] if outcome["released"] else []
            if archived:
                print(f"  {len(archived)} record(s) archived")
    elif args.project_command == "remove":
        removed = coordinator.remove_project(args.project_id)
        print(
            f"Removed project {removed['project_id']} from the live state "
            f"({len(removed['archived_tasks'])} task record(s) archived)"
        )
        if removed.get("status_moved_to"):
            print(f"  status record moved to {removed['status_moved_to']}")
    elif args.project_command == "status":
        _print_project_status(coordinator.project_status(args.project_id), show_all=args.all)
    elif args.project_command == "domain":
        project = coordinator.set_project_domains(args.project_id, args.domains)
        configured = project.get("domains") or []
        print(
            f"{_glyph_for(coordinator, args.project_id)} {args.project_id} "
            + (
                f"defaults to domain {', '.join(configured)}"
                if configured
                else "has no default domain; tasks need --domain"
            )
        )
    elif args.project_command == "note":
        entry = coordinator.record_situation(
            args.project_id, args.text, supersedes=args.supersedes
        )
        print(f"Recorded {entry['id']}: {entry['text']}")
    elif args.project_command == "action":
        entry = coordinator.record_project_action_item(
            args.project_id,
            args.text,
            source=args.source,
            task_id=args.task_id,
        )
        print(f"Recorded action {entry['id']}: {entry['text']}")
    elif args.project_command == "resolve":
        entry = coordinator.resolve_action_item(args.project_id, args.item_id, note=args.note)
        print(f"Closed {entry['id']}: {entry['text'][:100]}")
    elif args.project_command == "add":
        project = coordinator.register_project(
            args.name,
            args.root,
            project_id=args.project_id,
            delivery_policy=args.delivery,
            init_git=args.init_git,
            confirm=args.confirm,
        )
        print(f"Registered {_project_label(project)}  root={project['root']}  delivery={project['delivery_policy']}")
    else:
        _discover_if_configured(coordinator, helm_root)
        _print_projects(coordinator.list_projects())
    return 0


def _cmd_task(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.task_command == "create":
        task = coordinator.create_task(
            args.project_id,
            args.brief,
            delivery_policy=args.delivery,
            domain=args.domain,
            agent=args.agent,
            model=args.model,
            effort=args.effort,
            shape=args.shape,
            shape_reason=args.shape_reason,
            blocked_by=args.blocked_by,
            ticket=args.ticket,
            no_domain=args.no_domain,
            read_only=args.read_only,
            base=args.base,
            new=args.new,
            adopt_dirty_base=args.adopt_dirty_base,
            skill_set=args.skill_set,
        )
        _relabel_leads_named_by(coordinator, task)
        print(f"Created task {task['id']} [{task['status']}] project={task['project_id']} policy={task['delivery_policy']}")
        adopted = task.get("adopted_base_changes")
        if adopted:
            print(
                f"  Adopted {adopted['path_count']} uncommitted path(s) from the project "
                f"checkout as the branch's first commit {adopted['start_commit'][:12]}; "
                "the checkout is back at HEAD."
            )
            print(f"  To put them back instead (they return unstaged): {adopted['restore']}")
    elif args.task_command == "allocate":
        task = coordinator.allocate_task(args.task_id)
        print(f"Allocated {task['id']} workspace={task['workspace']} branch={task['branch']}")
    elif args.task_command == "inspect":
        _print_inspect(coordinator.inspect_task(args.task_id))
    elif args.task_command == "provenance":
        provenance = coordinator.task_provenance(args.task_id)
        if args.as_json:
            print(json.dumps(provenance, indent=2))
        else:
            print(coordinator.render_provenance(provenance), end="")
        return 0
    elif args.task_command == "evidence":
        detail = {}
        if args.detail:
            # A bad --detail used to surface as a raw json.loads
            # message ("Expecting value: line 1 column 1"), which
            # names neither the flag nor what it wanted. The most
            # likely mistake is prose, because the surrounding report
            # is prose.
            try:
                parsed = json.loads(args.detail)
            except json.JSONDecodeError as error:
                raise HelmError(
                    f"--detail must be a JSON object of per-package counts, "
                    f'e.g. \'{{"packages/foo": "12/12"}}\' -- could not parse '
                    f"it ({error.msg} at position {error.pos})"
                ) from error
            if not isinstance(parsed, dict):
                raise HelmError("--detail must be a JSON object")
            detail = parsed
        for item in args.suite:
            name, sep, count = item.partition("=")
            if not sep or not name.strip() or not count.strip().isdigit():
                raise HelmError(f"--suite takes NAME=COUNT, not {item!r}")
            detail[name.strip()] = int(count)
        recorded = coordinator.record_task_evidence(
            args.task_id,
            tip=args.tip,
            command=args.suite_command,
            exit_code=args.exit_code,
            detail=detail or None,
            cases=args.cases,
            check=args.check_name,
        )
        ran = recorded.get("cases")
        print(
            f"Recorded full-suite evidence for {args.task_id} at "
            f"{recorded['tip']} (exit {recorded['exit']}, "
            + (f"{ran} case(s) ran)" if ran is not None else "case count not reported)")
        )
        if ran == 0:
            print(
                "  0 cases ran: this is not evidence. A filter that matches nothing "
                "still exits green; select at suite level or verify the count, then re-record."
            )
        elif ran is None:
            print(
                "  No case count: say what ran with --cases <n> or --suite <name>=<count>; "
                "a critical task is not approved without it."
            )
    elif args.task_command == "reopen":
        task = coordinator.reopen_task(args.task_id, args.note)
        print(
            f"Reopened task {task['id']} from {task['reopened_from']}; "
            f"it is now {task['status']} and can take another round"
        )
        print(
            "  Continue it with helm task continue "
            f"{task['id']} --brief \"...\" --read-only|--state-changing"
        )
    elif args.task_command == "approve":
        task = coordinator.approve_task(
            args.task_id, args.note, grant_id=args.grant_id
        )
        under = task["approval"].get("grant_id")
        authority = f" under standing grant {under}" if under else ""
        print(
            f"Approved task {task['id']}{authority}; "
            "merge remains an explicit separate command"
        )
    elif args.task_command == "pr":
        pushed = coordinator.publish_task_branch(
            args.task_id,
            remote=args.remote,
            grant_id=args.grant_id,
            confirm=args.confirm,
        )
        print(
            f"Pushed {pushed['branch']} -> {pushed['remote']} "
            f"(authorized by {pushed['authorized_by']})"
        )
        if not args.no_open:
            _open_pull_request(coordinator, args.task_id, pushed)
            with contextlib.suppress(HelmError, OSError):
                task = coordinator.inspect_task(args.task_id)["task"]
                if task.get("status") in {"pr-open", "pr-merged"}:
                    _release_finished_space(coordinator, task)
    elif args.task_command == "delivery":
        task = coordinator.set_task_delivery(args.task_id, args.policy)
        print(
            f"Task {task['id']} delivers by {task['delivery_policy']}"
            f"  branch={task.get('branch') or '-'}"
        )
    elif args.task_command == "pr-status":
        task = coordinator.record_pr_status(
            args.task_id,
            state=args.state,
            url=args.url,
            comments=args.comments,
            checks=args.checks,
            review_decision=args.review_decision,
            merge_commit=args.merge_commit,
            head_commit=args.head_commit,
        )
        delivery = task.get("delivery") or {}
        print(
            f"Recorded PR {args.state} for task {task['id']} "
            f"[{task['status']}]"
            + (f" {delivery.get('url')}" if delivery.get("url") else "")
        )
        if task["status"] == "pr-merged":
            _release_finished_space(coordinator, task)
    elif args.task_command == "pr-sync":
        task = _sync_pull_request_status(coordinator, args.task_id)
        delivery = task.get("delivery") or {}
        print(
            f"Synced PR for task {task['id']} [{task['status']}]"
            + (f" {delivery.get('url')}" if delivery.get("url") else "")
        )
        if task["status"] == "pr-merged":
            _release_finished_space(coordinator, task)
    elif args.task_command == "shape":
        reshaped = coordinator.reshape_task(args.task_id, args.shape, reason=args.reason)
        history = reshaped.get("shape_history") or [{}]
        print(
            f"Task {reshaped['id']} is now shaped {reshaped['shape']}"
            f" (was {history[-1].get('from')})"
            + (f": {args.reason}" if args.reason else "")
        )
    elif args.task_command == "amend":
        amended = coordinator.amend_contract(args.task_id, args.text, confirm=args.confirm)
        amendments = amended.get("contract_amendments") or []
        print(
            f"Amended the contract for task {amended['id']} (amendment {len(amendments)}); "
            "its next review round reads the original contract and every amendment in order."
        )
        for line in _deliver_contract_amendment(coordinator, amended, amendments[-1], len(amendments)):
            print(line)
    elif args.task_command == "cost":
        usage = coordinator.task_usage(args.task_id, with_reviews=not args.no_reviews)
        if args.as_json:
            print(json.dumps(usage, indent=2))
            return 0
        print(f"Usage for task {args.task_id}:")
        for entry in usage["workers"]:
            where = (
                f"{len(entry['transcripts'])} transcript(s), {entry['turns']} turns"
                if entry["metered"] else "no transcript Helm can read"
            )
            dollars = entry.get("cost_usd")
            print(
                f"  {entry['worker_id']} [{entry.get('role') or 'worker'} on "
                f"{entry['agent']}] {where}: in={entry['input_tokens']} "
                f"out={entry['output_tokens']} "
                f"cache_read={entry['cache_read_input_tokens']} "
                f"cache_write={entry['cache_creation_input_tokens']}"
                + (f" models={','.join(entry['models'])}" if entry["models"] else "")
                + (
                    f" cost=${dollars:.2f} ({entry.get('cost_source') or 'reported'})"
                    if isinstance(dollars, (int, float)) else ""
                )
            )
        total = usage["total"]
        unpriced = total.get("unpriced_models") or []
        print(
            f"  total: {total['turns']} turns, in={total['input_tokens']} "
            f"out={total['output_tokens']} cache_read={total['cache_read_input_tokens']} "
            f"cache_write={total['cache_creation_input_tokens']}"
            + (
                f", peak context {_peak_cell(total.get('peak_context'))}"
                if total.get("peak_context") else ""
            )
            + (f", cost=${total['cost_usd']:.2f}" if total["cost_known"] else ", cost: not known")
            + (
                f"; unpriced: {', '.join(unpriced)} (set model.prices.<model>)"
                if unpriced else ""
            )
        )
        return 0
    elif args.task_command == "outcome":
        _print_outcome(coordinator.task_outcome(args.task_id))
    elif args.task_command == "deliver":
        _print_delivery(coordinator.deliver_task_artifacts(args.task_id, force=args.force))
    elif args.task_command == "merge":
        task = coordinator.merge_task(args.task_id, rebase=args.rebase)
        rebased = (task.get("approval") or {}).get("rebased_from")
        if rebased:
            print(
                f"Rebased {task['branch']} from {rebased[:12]} onto "
                f"{task['approval']['rebased_onto'][:12]} with an unchanged patch "
                f"({task['approval']['patch_id'][:12]})"
            )
        print(f"Merged task {task['id']} with local fast-forward")
        # A merge moves tracked files only. Without this the rendered
        # video -- the actual product -- stays in the worktree and dies
        # with it. Auto-cleanup delivers first, so this is usually a
        # no-op reporting "identical"; it still runs for the roots that
        # do not auto-clean.
        try:
            delivered = task.get("delivered_artifacts")
            _print_delivery(
                delivered
                if delivered is not None
                else coordinator.deliver_task_artifacts(args.task_id)
            )
        except (HelmError, OSError) as error:
            # Never silent. A swallowed failure here is how a finished
            # render was lost with every record saying the merge went
            # fine.
            print(
                f"  WARNING: build outputs were NOT delivered: {error}",
                file=sys.stderr,
            )
        _release_finished_space(coordinator, task)
    elif args.task_command == "continue":
        task = coordinator.continue_task(
            args.task_id, args.brief, read_only=args.read_only, skill_set=args.skill_set
        )
        print(
            f"Task {task['id']} reopened for round {len(task.get('rounds', [])) + 1} "
            f"in {task['workspace']}"
        )
        print(f"  branch {task.get('branch') or '(none)'} — launch a worker to run it")
    elif args.task_command == "discard":
        task = coordinator.discard_task(
            args.task_id, note=args.note, force_dirty=args.force_dirty
        )
        record = task.get("discard") or {}
        print(f"Discarded task {task['id']} (was {record.get('from_status')}): {record.get('note')}")
        if record.get("tip"):
            unpushed = record.get("unpushed_commits")
            counted = "an unknown number of" if unpushed is None else str(unpushed)
            print(
                f"  branch {record['branch']} was at {record['tip']}, "
                f"with {counted} commit(s) on no remote"
            )
            if task.get("branch_removed"):
                print(
                    "  recover it while the reflog keeps it: "
                    f"git branch {record['branch']} {record['tip']}"
                )
        if record.get("dirty_discarded"):
            print(f"  uncommitted changes thrown away: {len(record['dirty_discarded'])} path(s)")
        if record.get("incomplete"):
            print(f"  NOT finished: {record['incomplete']}")
            print(
                "  Fix that, then run this command again to finish; until then it stays "
                "on your list as a decision"
            )
        _release_finished_space(coordinator, task)
        with contextlib.suppress(HelmError, OSError):
            if coordinator.archive_tasks([task["id"]])["archived"]:
                print(f"  record archived to state/archive/tasks/{task['id']}.json")
    elif args.task_command == "cleanup":
        task = coordinator.cleanup_task(
            args.task_id, delete_branch=args.delete_branch
        )
        print(f"Cleaned task {task['id']} workspace (dirty/unresolved work is always refused)")
        if not task.get("branch"):
            pass  # a foreman drives rather than edits and owns no branch
        elif task.get("branch_removed"):
            print(f"  branch {task['branch']} deleted")
        else:
            print(
                f"  branch {task['branch']} kept; its task log says why (helm "
                f"inspect {task['id']}). A branch holding commits no remote has "
                "is never deleted; one that is pushed is discarded with "
                f"helm task cleanup {task['id']} --delete-branch"
            )
        _release_finished_space(coordinator, task)
        with contextlib.suppress(HelmError, OSError):
            waiting = coordinator.waiting_learnings(task_id=task["id"])
            if waiting:
                print(
                    f"  {len(waiting)} learning proposal(s) from this task await a decision: "
                    f"helm learning triage --task {task['id']}"
                )
        # A cleaned task's record can no longer change, so it leaves
        # the live document here, where the commander already decided
        # the task was finished.
        with contextlib.suppress(HelmError, OSError):
            if coordinator.archive_tasks([task["id"]])["archived"]:
                print(f"  record archived to state/archive/tasks/{task['id']}.json")
    return 0


def _cmd_worker(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.worker_command == "launch":
        # Herdr by default, like `helm run`. A worker started off to
        # the side has nowhere to be looked at, which matters most for
        # the agents a foreman spawns: it launches through this
        # command, so every one of them used to land invisible while
        # the foreman itself sat in a tab. The adapter falls back to
        # the process launcher when Herdr is unavailable, so this
        # changes where a worker is shown, never whether it runs.
        launcher = (
            HerdrAdapter(coordinator).launch_task
            if args.herdr
            else coordinator.launch_worker
        )
        worker = launcher(
            args.task_id,
            args.worker_command_text,
            wait=not args.asynchronous,
            domain=args.domain,
            agent=args.agent,
        )
        _ensure_foreman(
            coordinator, worker["project_id"], herdr=args.herdr,
            ticket=_ticket_of_task(coordinator, worker.get("task_id")),
            task_id=worker.get("task_id"),
        )
        print(
            f"Worker {worker['id']} [{worker['status']}] task={worker['task_id']} "
            f"pid={worker.get('pid')} agent={worker.get('agent_id', 'default')} "
            f"reason={worker.get('agent_reason', '')}"
        )
        _print_presentation_note(worker)
    elif args.worker_command == "round":
        adapter = HerdrAdapter(coordinator)
        data = coordinator.store.load()
        # The resident is the task's most recent worker whose pane
        # still exists. Its RECORD is usually settled -- a terminal
        # result settles the worker while the interactive session
        # stays open -- so liveness here means the pane, not the
        # status field.
        candidates = sorted(
            (
                w for w in data.get("workers", {}).values()
                if w.get("task_id") == args.task_id
            ),
            key=lambda w: (w.get("started_at") or "", w.get("id") or ""),
        )
        resident = None
        if candidates and not args.fresh:
            latest = candidates[-1]
            layout = (
                data.get("integrations", {}).get("herdr", {})
                .get("workers", {}).get(latest["id"])
            )
            if layout is not None:
                resident = latest
        if resident is not None:
            task = coordinator.continue_task(
                args.task_id, args.brief,
                read_only=args.read_only,
                effort=args.effort,
                reuse_worker=(
                    resident["id"]
                    if resident.get("status") == "running" else None
                ),
            )
            round_no = len(task.get("rounds", [])) + 1
            try:
                delivered = adapter.answer_worker(
                resident["id"],
                f"ROUND {round_no} for your task {args.task_id} "
                f"({'read-only' if args.read_only else 'state-changing'}). "
                "Same worktree, same branch, same reporting protocol; finish "
                f"with one result. BRIEF: {args.brief}",
                )
            except HerdrUnavailable:
                # A vanished pane mid-delivery is the same fact as a
                # refused delivery: the resident cannot take the
                # round. Raw provider errors used to escape here and
                # strand the task in its just-continued state.
                delivered = False
            if delivered:
                print(
                    f"Round {round_no} delivered into live worker "
                    f"{resident['id']} on {args.task_id}"
                )
                return 0
            # The session looked alive but the round never landed in it.
            # A resident nobody can reach is a dead driver: stand it
            # down and fall through to a fresh launch, saying so.
            coordinator.stop_worker(
                resident["id"],
                reason="round delivery failed; replacing the resident session",
            )
            # Stopping a still-"running" resident fails its task, but
            # this round was just opened on it: the failure belongs to
            # the dead session, not the round. Restore the round's own
            # state so the fresh launch below is not refused.
            with coordinator.store.locked() as data:
                stopped_task = data["tasks"][args.task_id]
                if stopped_task.get("status") == "failed":
                    stopped_task["status"] = "allocated"
            print(
                f"Live session {resident['id']} did not accept the round; "
                "stopped it and launching a fresh worker"
            )
        else:
            coordinator.continue_task(
                args.task_id, args.brief, read_only=args.read_only,
                effort=args.effort,
            )
        try:
            worker = adapter.launch_task(args.task_id, None, wait=False)
        except BaseException:
            # The round was opened but its worker never launched.
            # Left as-is the task sits in "allocated", which no later
            # round may continue from -- so put back the settled
            # status the round found it in.
            with coordinator.store.locked() as failed_data:
                stranded = failed_data["tasks"][args.task_id]
                if stranded.get("status") == "allocated":
                    stranded["status"] = "completed"
            raise
        print(
            f"Round launched with fresh worker {worker['id']} on {args.task_id}"
        )
    elif args.worker_command == "poll":
        worker = coordinator.poll_worker(args.worker_id)
        print(f"Worker {worker['id']} [{worker['status']}] task={worker['task_id']} exit={worker.get('exit_code')}")
    elif args.worker_command == "wait":
        worker = coordinator.wait_worker(args.worker_id)
        print(f"Worker {worker['id']} [{worker['status']}] task={worker['task_id']} exit={worker.get('exit_code')}")
    elif args.worker_command in {"message", "report"}:
        payload: dict[str, Any] = {}
        if args.payload:
            parsed = json.loads(args.payload)
            if not isinstance(parsed, dict):
                raise HelmError("--payload must be a JSON object")
            payload.update(parsed)
        if args.path:
            payload["path"] = args.path
        if args.action:
            payload["action"] = args.action
        if args.subject:
            payload["subject"] = args.subject
        if args.review_round:
            payload["review_episode"] = args.review_round
        if args.type == "approval-needed" and not args.action:
            # Refused at the edge as well as in core, so the worker gets
            # the usable form rather than a validation error.
            raise HelmError(
                "--type approval-needed needs --action naming exactly what "
                "you would do: push, publish, delete, or external"
            )
        if args.wait is not None and args.type != "question":
            raise HelmError(
                "--wait goes with --type question: only a question has an "
                "answer to wait for"
            )
        task = coordinator.record_worker_message(
            args.worker_id,
            args.type,
            args.text,
            payload=payload,
            requested_status=args.status,
        )
        # Push the update onward to the project's pane now.  Presentation
        # must never decide whether the report itself was recorded.
        released = False
        released_tabs: list[str] = []
        routed: list[str] = []
        with contextlib.suppress(HelmError, OSError):
            adapter = HerdrAdapter(coordinator)
            adapter.route_worker_messages(args.worker_id)
            # Before anything closes. This command runs inside the
            # worker's own pane, so its output is printed onto the
            # surface the next two calls are about to remove; the
            # outcome and the decision it leaves have to reach the
            # driver, the project's own pane, and the durable record
            # first. A live foreman is one of those channels, not a
            # precondition -- a project without a driver is exactly the
            # case that needed telling.
            if args.type in Coordinator.TERMINAL_REPORT_KINDS:
                routed = adapter.notify_coordinator(args.worker_id)["channels"]
            released_tabs = adapter.release_finished_tabs()
            # A reported, clean finish releases the project's space.
            released = adapter.close_project_space_if_finished(task["project_id"])
        told_foreman = "foreman" in routed
        print(f"Recorded {args.type} for task {task['id']} [{task['status']}]")
        if args.type == "result" and task.get("role") == "reviewer":
            mine = [
                m for m in coordinator.store.load().get("messages", [])
                if m.get("worker_id") == args.worker_id
            ]
            if mine and (mine[-1].get("payload") or {}).get("stale_review_result"):
                waiting = coordinator._current_review_round(task) or {}
                print(
                    "  Not counted as a verdict: it does not name the review round "
                    f"waiting on one. If it is round {waiting.get('round')}'s verdict, "
                    f"send it again with --review-round {waiting.get('episode')}.",
                    file=sys.stderr,
                )
        turns_worker = coordinator.store.load().get("workers", {}).get(args.worker_id) or {}
        if args.wait is not None and turns_worker.get("execution_mode") == "turns":
            # A turn cannot be answered from inside itself: the answer
            # is the prompt that opens the next one. Waiting here would
            # hold the turn open for an answer that can only arrive
            # after it ends.
            print("  You run in turns: end this turn now; Helm's answer opens your next one.", flush=True)
            return 0
        if args.wait is not None:
            # The question returns its answer. Request and response
            # inside the worker's own tool call: no pane, no
            # keystrokes, no UI state to guess, on every runtime.
            print(f"  Waiting up to {args.wait:g}s for Helm's answer...", flush=True)
            notes = coordinator.wait_inbox(args.worker_id, args.wait)
            if notes:
                print(_format_inbox(args.worker_id, notes), end="")
                return 0
            print(
                f"  No answer within {args.wait:g}s. Keep waiting with: helm worker "
                f"inbox {args.worker_id} --wait {args.wait:g} (run it in the background "
                "if your harness can wake you when a command exits), and keep working "
                "on anything the answer does not block."
            )
            return 3
        if args.type == "approval-needed":
            hold = coordinator.task_hold(task) or {}
            print(
                "  The task is paused, not finished; this session stays open. "
                "A human authorizes it with: helm approval release "
                f"{task['id']} --action {hold.get('action') or '<action>'} --confirm"
            )
            print(
                "  When told it is approved, run helm worker action-start "
                f"{args.worker_id} immediately before acting; it checks the "
                "approval against this exact state and spends it once."
            )
            # Said here because this is the moment a session learns it is
            # holding one. A worker that later has to stand down without
            # acting used to be deadlocked: it could not report and could not
            # let go, and the only exit failed a task whose work was done.
            print(
                f"  If the action turns out not to be needed: helm worker withdraw "
                f"{args.worker_id} --reason \"...\" takes the request back. It "
                "authorizes nothing and leaves the task answerable."
            )
        if told_foreman:
            print("  Told the project's task lead; it is theirs to act on")
        if routed:
            print(f"  Routed the final outcome to: {', '.join(routed)}")
        if released_tabs:
            print(f"  Closed {len(released_tabs)} finished worker tab(s)")
        if released:
            print(f"Closed the Herdr space for project {task['project_id']}")
        # Say it here too. The gate is recorded either way, but the
        # coordinator reading this line is the one who can act on it
        # now rather than at the next `helm status`.
        if args.type in Coordinator.TERMINAL_REPORT_KINDS:
            for item in coordinator.open_action_items(task["project_id"]):
                if item.get("kind") != DELIVERY_DECISION_KIND:
                    continue
                scope = f"task {item['task_id']}" if item.get("task_id") else "project"
                print(f"  Commander decision pending on {scope}: {item['text']}")
    elif args.worker_command == "reconcile":
        result = coordinator.reconcile_worker(args.worker_id, args.evidence)
        print(
            f"Reconciled {result['worker']} ({result['was']} -> running); "
            f"task {result['task']} follows"
        )
    elif args.worker_command == "stop":
        # Through the adapter, because a Herdr worker's pane is what
        # is actually running it; core settles the record either way.
        stopped = HerdrAdapter(coordinator).stop_worker(
            args.worker_id, args.reason
        )
        # A root standing a lead down takes its work over; said on the
        # record, or the work reads as orphaned and gets another lead.
        handed: list[str] = []
        if coordinator.caller_role() == "root":
            handed = coordinator.hand_lead_work_to_root(stopped["id"])
        where = []
        if stopped.get("signalled"):
            where.append("process signalled")
        if stopped.get("tab_closed"):
            where.append("pane closed")
        print(
            f"Stopped worker {stopped['id']} [{stopped['status']}] "
            f"task={stopped['task_id']}"
            + (f" ({', '.join(where)})" if where else "")
        )
        print(
            "  Its log and worktree are kept as evidence; remove them with "
            f"helm task cleanup {stopped['task_id']}"
        )
        if handed:
            print(
                f"  You now drive {', '.join(handed)}; no lead will be appointed for "
                "that work until you hand it off with helm lead or helm route"
            )
        with contextlib.suppress(HelmError, OSError):
            if HerdrAdapter(coordinator).close_project_space_if_finished(
                stopped["project_id"]
            ):
                print(f"Closed the Herdr space for project {stopped['project_id']}")
    elif args.worker_command == "action-start":
        started = coordinator.start_authorized_action(args.worker_id)
        print(
            f"Authorized: {started['action']} for task {started['task_id']} "
            f"[{started['status']}]"
        )
        if started.get("note"):
            print(f"  Commander's note: {started['note']}")
        print(
            "  This authorization is now spent. Act, then report the outcome "
            "with --type result and any receipt in --payload."
        )
        with contextlib.suppress(HelmError, OSError):
            HerdrAdapter(coordinator).route_worker_messages(args.worker_id)
    elif args.worker_command == "withdraw":
        withdrawn = coordinator.withdraw_task_hold(args.worker_id, reason=args.reason)
        print(
            f"Withdrew the request for {withdrawn['action']} on task "
            f"{withdrawn['task_id']} [{withdrawn['task_status']}]"
        )
        print(
            "  Nothing was authorized and nothing is spent. Ask again when the "
            "work is in a state worth deciding about."
        )
    elif args.worker_command == "feedback":
        # A hook must never block or alter the prompt it observes: whatever
        # happens here, it prints nothing and exits 0.
        with contextlib.suppress(Exception):
            payload = json.loads(sys.stdin.read() or "{}")
            prompt = payload.get("prompt") if isinstance(payload, dict) else None
            if isinstance(prompt, str):
                coordinator.record_pane_feedback(args.worker_id, prompt)
        return 0
    elif args.worker_command == "inbox":
        identity = coordinator.caller_identity()
        worker_id = args.worker_id or identity["worker_id"]
        if not worker_id:
            raise HelmError("name the worker whose inbox to read")
        if identity["role"] != "root" and worker_id != identity["worker_id"]:
            # A message to one worker is that worker's context and
            # nobody else's -- the same wall as every other read.
            print(
                f"helm: a worker reads only its own inbox; you are "
                f"{identity['worker_id']} (by {identity['evidence']})",
                file=sys.stderr,
            )
            return 2
        if args.wait is not None:
            notes = coordinator.wait_inbox(worker_id, args.wait)
        elif args.peek:
            notes = coordinator.inbox_notes(worker_id)
        else:
            notes = coordinator.read_inbox(worker_id, watch=args.changes)
        if notes:
            print(_format_inbox(worker_id, notes), end="")
        elif args.wait is not None:
            print(
                f"No message for {worker_id} within {args.wait:g}s; "
                "run this again to keep waiting."
            )
            return 3
        elif not args.changes:
            print(f"No unread messages for {worker_id}.")
        return 0
    elif args.worker_command == "interrupt":
        coordinator.require_same_project(args.worker_id, "worker interrupt")
        sent = False
        with contextlib.suppress(HelmError, OSError):
            sent = HerdrAdapter(coordinator).interrupt_worker(args.worker_id)
        print(
            f"Interrupted worker {args.worker_id}"
            if sent else f"Could not reach worker {args.worker_id}'s session to interrupt it"
        )
        return 0 if sent else 1
    elif args.worker_command == "answer":
        # One worker, one driver. Two answers inside two minutes is a
        # root and a foreman both replying to the same question, and the
        # second lands while the agent is already acting on the first --
        # interleaving with its own redraw and reading as an interrupt.
        # Refuse rather than deliver, because two answers that disagree
        # race and the later one wins silently.
        # One project, one worker. An agent addressing a worker in
        # another project is a context leak the receiver cannot undo,
        # and --force must not buy past it -- it exists for a
        # deliberate follow-up to your OWN worker, not for a boundary.
        coordinator.require_same_project(args.worker_id, "worker answer")
        # Who is answering, recorded on the answer itself: the same driver
        # following up is not a second driver, and a refusal has to say who
        # the other one was.
        sender = coordinator.caller_identity().get("worker_id") or "root"
        racing = (
            None if args.force
            else coordinator.recent_answer(args.worker_id, sender=sender)
        )
        if racing is not None:
            other = (racing.get("payload") or {}).get("sender") or "an unrecorded sender"
            print(
                f"Refusing: worker {args.worker_id} was already answered at "
                f"{racing.get('created_at')} by {other}, which is inside Helm's "
                f"{int(Coordinator.ANSWER_RACE_SECONDS)}s window."
            )
            print(
                "  That is what two drivers answering one worker looks like. "
                "Decide who is driving this task and let them answer; ask the "
                "other for status instead."
            )
            print(f"  Deliberate follow-up? Resend with --force.")
            print(f"  Already sent: {(racing.get('text') or '')[:160]}")
            return 1
        # Record first: the answer is part of the task's audit trail
        # whether or not a presentation surface can deliver it.
        task = coordinator.record_worker_message(
            args.worker_id, "answer", args.text,
            payload={"via": Coordinator.ANSWER_VIA_DRIVER, "sender": sender},
        )
        # The inbox note IS the delivery; the pane is only a wake. Its
        # id is the recorded message's id, so the two are one record.
        recorded = coordinator.latest_answer(args.worker_id) or {}
        note = coordinator.leave_inbox_note(
            args.worker_id, args.text, note_id=recorded.get("id")
        )
        outcome = "unreachable"
        delivery: dict[str, Any] = {}
        with contextlib.suppress(HelmError, OSError):
            adapter = HerdrAdapter(coordinator)
            adapter.answer_worker(args.worker_id, args.text, note=note)
            outcome = adapter.last_wake_outcome
            delivery = dict(adapter.last_turn_delivery or {})
        words = (
            _turn_delivery_words(delivery) if delivery
            else _INBOX_DELIVERY_WORDS.get(outcome, _INBOX_DELIVERY_WORDS["unreachable"])
        )
        print(f"Answered worker {args.worker_id} for task {task['id']} [{words}]")
        if delivery.get("state") == "stranded":
            # The answer is recorded and in the inbox, but nothing will act on
            # it. Exiting 0 here is how a stranded answer read as a sent one.
            return 1
    return 0


def _cmd_learning(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.learning_command == "teach":
        taught = coordinator.teach(
            args.fact, domain=args.domain, project_id=args.project_id, note=args.note
        )
        print(f"Taught {taught['id']} and applied it to {taught['applied_path']}")
        print(f"  {taught['proposed_fact']}")
    elif args.learning_command == "mine":
        mined = coordinator.mine_learnings(days=args.days, dry_run=args.dry_run)
        verb = "would propose" if mined["dry_run"] else "proposed"
        print(f"Mined the last {mined['days']:g} day(s): {mined['clusters']} recurring point(s), {verb} {len(mined['proposed'])}")
        for entry in mined["proposed"]:
            if mined["dry_run"]:
                print(f"  [{entry['source']}] {entry['domain_id']} ({', '.join(entry['tasks'])}): {entry['fact'][:160]}")
            else:
                print(f"  {entry['id']} {entry['domain_id']}: {entry['proposed_fact'][:160]}")
        if not mined["dry_run"] and mined["proposed"]:
            print("  Decide them with: helm learning triage --approve <ids> --reject <ids>")
    elif args.learning_command == "triage":
        approve = [p for p in args.approve.split(",") if p.strip()]
        reject = [p for p in args.reject.split(",") if p.strip()]
        if approve or reject:
            decided = coordinator.triage_learnings(
                approve=approve, reject=reject, scope=args.scope, note=args.note
            )
            for proposal in decided["applied"]:
                print(f"applied  {proposal['id']} -> {proposal['applied_path']}")
            for proposal in decided["rejected"]:
                print(f"rejected {proposal['id']}")
            for failure in decided["failed"]:
                print(f"FAILED   {failure['proposal_id']}: {failure['reason']}")
            return 1 if decided["failed"] else 0
        waiting = coordinator.waiting_learnings(task_id=args.task_id, project_id=args.project_id)
        if not waiting:
            print("No learning proposals are waiting.")
            return 0
        print(f"{len(waiting)} learning proposal(s) waiting:")
        for proposal in waiting:
            age_days = max(0.0, (time.time() - _dt.datetime.fromisoformat(
                str(proposal.get("created_at", "")).replace("Z", "+00:00")
            ).timestamp()) / 86400) if proposal.get("created_at") else 0.0
            origin = proposal.get("origin") or "task"
            evidence = len(proposal.get("source_message_ids") or []) + len(proposal.get("source_artifact_ids") or [])
            conflict = " CONFLICTS" if proposal.get("conflicts") else ""
            print(
                f"  {proposal['id']} {age_days:4.0f}d {proposal['domain_id']:<20} [{origin}; "
                f"{evidence} evidence]{conflict}: {proposal['proposed_fact'][:140]}"
            )
        print("Decide with: helm learning triage --approve a,b --reject c [--scope project] [--note '...']")
    elif args.learning_command == "stats":
        stats = coordinator.knowledge_stats()
        print(
            f"{stats['proposals']} proposal(s): "
            + ", ".join(f"{k} {v}" for k, v in sorted(stats["by_status"].items()))
            + f"; {stats['stale']} waiting more than {7} days"
        )
        print("  by origin: " + ", ".join(f"{k} {v}" for k, v in sorted(stats["by_origin"].items())))
    elif args.learning_command == "propose":
        proposals = coordinator.generate_learning_proposals(
            args.task_id,
            domain=args.domain,
            fact=args.fact,
            rationale=args.rationale,
            confidence=args.confidence,
            artifact_ids=args.artifact_ids,
            message_ids=args.message_ids,
        )
        for proposal in proposals:
            _print_learning(proposal)
    elif args.learning_command == "list":
        proposals = coordinator.list_learning_proposals(
            domain=args.domain, status=args.status, task_id=args.task_id
        )
        if not proposals:
            print("No learning proposals.")
        for proposal in proposals:
            _print_learning(proposal)
    elif args.learning_command == "inspect":
        print(_json(coordinator.inspect_learning_proposal(args.proposal_id)))
    elif args.learning_command == "edit":
        proposal = coordinator.edit_learning_proposal(
            args.proposal_id,
            proposed_fact=args.fact,
            rationale=args.rationale,
            confidence=args.confidence,
        )
        _print_learning(proposal)
    elif args.learning_command == "approve":
        proposal = coordinator.approve_learning_proposal(
            args.proposal_id, args.note, actor=args.actor
        )
        _print_learning(proposal)
    elif args.learning_command == "reject":
        proposal = coordinator.reject_learning_proposal(
            args.proposal_id, args.note, actor=args.actor
        )
        _print_learning(proposal)
    elif args.learning_command == "apply":
        proposal = coordinator.apply_learning_proposal(
            args.proposal_id, actor=args.actor, scope=args.scope
        )
        _print_learning(proposal)
    return 0


def _cmd_agent(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.agent_command == "models":
        _print_agent_models(coordinator, as_json=args.agent_models_json)
    else:
        _print_agents(coordinator, check=args.agent_command == "check")
        if args.agent_command == "check" and getattr(args, "probe", False):
            _print_probe(coordinator)
    return 0


def _cmd_prefs(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator, helm_root = ctx.coordinator, ctx.helm_root
    return _prefs_command(coordinator, helm_root, args)


def _cmd_herdr(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    adapter = HerdrAdapter(coordinator)
    if args.herdr_command == "launch":
        worker = adapter.launch_task(
            args.task_id,
            args.worker_command_text,
            wait=not args.asynchronous,
            domain=args.domain,
            agent=args.agent,
        )
        mode = _launch_mode(worker, "terminal fallback")
        _ensure_foreman(
            coordinator, worker["project_id"],
            ticket=_ticket_of_task(coordinator, worker.get("task_id")),
            task_id=worker.get("task_id"),
        )
        print(
            f"Worker {worker['id']} [{worker['status']}] task={worker['task_id']} "
            f"pid={worker.get('pid')} mode={mode} "
            f"agent={worker.get('agent_id', 'default')} reason={worker.get('agent_reason', '')}"
        )
    elif args.herdr_command == "poll":
        worker = adapter.poll_worker(args.task_id)
        print(f"Worker {worker['id']} [{worker['status']}] task={worker['task_id']} exit={worker.get('exit_code')}")
    elif args.herdr_command == "wait":
        worker = adapter.wait_worker(args.task_id, timeout=args.timeout)
        print(f"Worker {worker['id']} [{worker['status']}] task={worker['task_id']} exit={worker.get('exit_code')}")
    elif args.herdr_command == "cleanup":
        print(f"Cleaned Herdr worker resources: {adapter.cleanup_task(args.task_id)}")
    elif args.herdr_command == "cleanup-project":
        print(f"Cleaned Herdr project resources: {adapter.cleanup_project(args.project_id)}")
    elif args.herdr_command == "cleanup-coordinator":
        print(f"Cleaned Herdr coordinator resources: {adapter.cleanup_coordinator()}")
    elif args.herdr_command == "relabel":
        for entry in adapter.relabel():
            if entry.get("error"):
                print(f"  {entry['kind']} {entry['id']}: {entry['error']}")
            else:
                print(f"  renamed {entry['kind']} -> {entry['label']}")
    return 0


def _cmd_status(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator, helm_root = ctx.coordinator, ctx.helm_root
    _discover_if_configured(coordinator, helm_root)
    _print_status(coordinator, args.project_id)
    return 0


def _cmd_skills(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    project = coordinator.get_project(args.project_id)
    if args.brief is not None:
        selection = coordinator.select_skills(
            project, {"id": "-", "brief": args.brief}, args.agent
        )
        print(selection["reason"])
        for skill in selection["selected"]:
            print(f"  {skill['id']}  {skill['path']}")
            print(f"    because: {skill['reason']}")
            print(f"    delivery: {skill['delivery']}")
        for entry in selection["skipped"]:
            print(f"  - {entry['id']}: {entry['reason']}")
        problems = selection["problems"]
    else:
        found = coordinator.discover_skills(project, args.agent)
        print(f"Roots read: {', '.join(found['roots'])}")
        if not found["skills"]:
            print("No readable skills in this project.")
        for skill in found["skills"]:
            print(f"  {skill['id']}  {skill['path']}")
            print(f"    {skill['description'][:200]}")
            if skill["duplicate_of"]:
                print(f"    also present at {skill['duplicate_of']}")
        problems = found["problems"]
    for problem in problems:
        # Reported rather than skipped in silence: a skill that cannot
        # be read is the case most likely to matter.
        print(f"  ! {problem.get('id') or '(root)'}: {problem['problem']}")
    return 1 if problems else 0


def _cmd_guide(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    # The id is checked before it touches a path: a domain is a
    # directory name under domains/, never a path of its own.
    if not _SAFE_DOMAIN_ID.fullmatch(args.domain_id):
        raise HelmError(f"unknown domain: {args.domain_id}")
    projects = coordinator.list_projects()
    domain_root = coordinator._domain_root(projects[0] if projects else {"root": "."})
    domain_dir = (domain_root / args.domain_id) if domain_root else None
    if domain_dir is None or not domain_dir.is_dir():
        raise HelmError(f"unknown domain: {args.domain_id}")
    knowledge = domain_dir / "knowledge.md"
    guardrails = domain_dir / "guardrails.md"
    if knowledge.is_file():
        text, omitted = bound_learned_knowledge(knowledge.read_text(encoding="utf-8", errors="replace"), str(knowledge))
        print(text.rstrip("\n"))
    else:
        print(f"(no knowledge.md for {args.domain_id})")
    if guardrails.is_file():
        print("\n--- guardrails ---\n")
        print(guardrails.read_text(encoding="utf-8", errors="replace").rstrip("\n"))
    return 0


def _cmd_domain(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    projects = coordinator.list_projects()
    catalogue = coordinator.domain_catalogue(projects[0] if projects else {"root": "."})
    if not catalogue:
        print("No domains found.")
        return 0
    print("Choose by what the task IS, not by words in its brief.")
    print("Pick a selectable domain, or none. Then pass --domain to helm run.\n")
    for entry in catalogue:
        if not entry["selectable"]:
            continue
        print(f"  {entry['id']}")
        print(f"    is for:  {entry['applies_to'] or '(undeclared)'}")
        for line in entry["use_when"]:
            print(f"    use when: {line}")
        for line in entry["not_for"]:
            print(f"    NOT for:  {line}")
        if entry["extends"]:
            print(f"    composes: {', '.join(entry['extends'])}")
        print()
    blocks = [e["id"] for e in catalogue if not e["selectable"]]
    if blocks:
        print(f"Building blocks (reached only via extends): {', '.join(blocks)}")
    return 0


def _cmd_watchdog(ctx: _Context, args: argparse.Namespace) -> int | None:
    # Root resolved here so a scheduler entry carries an absolute path:
    # a launchd agent or systemd timer has no shell, no cwd worth
    # trusting, and no idea which Helm root it was installed for.
    root_path = Path(args.helm_root).resolve() if args.helm_root else Path.cwd()
    if args.watchdog_command == "run":
        return watchdog_module.run(
            root_path, args.interval, once=args.once,
            notify_command=args.notify_command, remind_minutes=args.remind_after,
            heal=not args.no_heal,
        )
    if args.watchdog_command == "install":
        return watchdog_module.install(
            root_path, args.interval,
            notify_command=args.notify_command, remind_minutes=args.remind_after,
            heal=not args.no_heal,
        )
    if args.watchdog_command == "restart":
        return watchdog_module.restart()
    return watchdog_module.uninstall(root_path)


def _cmd_eval(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    return _eval_command(coordinator, args)


def _cmd_adopt(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator, helm_root = ctx.coordinator, ctx.helm_root
    if helm_root is None:
        raise HelmError("adopt needs a Helm root; run it from one, or pass --root")
    adopted = coordinator.adopt_project(
        args.path, helm_root=helm_root, project_id=args.project_id, label=args.label,
        delivery_policy=args.delivery, domains=args.domains, base_branch=args.base_branch,
        foreman=not args.no_foreman, review=not args.no_review,
        agent=args.agent, model=args.model, effort=args.effort,
    )
    project = adopted["project"]
    print(f"Adopted {project['id']} at {adopted['root']}")
    if adopted["cloned_from"]:
        print(f"  cloned from {adopted['cloned_from']}; the original was not touched")
    if adopted["settings_written"] is not None:
        print(f"  wrote {adopted['settings_file']}:")
        for key, value in adopted["settings_written"].items():
            print(f"    {key}: {value}")
    else:
        print(f"  kept the existing {adopted['settings_file']}")
    print(f"  base branch: {project.get('base_branch')}   delivery: {project.get('delivery_policy')}")
    print(f"  task lead: {'no' if project.get('foreman') is False else 'appointed on the first request'}"
          f"   review: {'no' if project.get('review') is False else 'independent, on a different model'}")
    report = doctor_module.run(coordinator, helm_root, project["id"])
    for line in doctor_module.render_text(report):
        print(line)
    print(f"Next: helm route {project['id']} \"<what you want done, in your own words>\"")
    # The project is adopted either way; the exit code says whether
    # its own preflight found something that would stop the first
    # task. Root-level warnings are printed above and are not this
    # project's fault.
    broken = [f for f in report.findings if f.scope == "project" and f.severity == doctor_module.ERROR]
    return 1 if broken else 0


def _cmd_ledger(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    report = coordinator.ledger(days=args.days, project_id=args.project_id)
    if args.as_json:
        print(json.dumps(report, indent=2))
        return 0
    _print_ledger(report)
    return 0


def _cmd_state(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.state_command == "stats":
        stats = coordinator.state_stats()
        print(f"{stats['state_file']}: {stats['bytes'] / 1_000_000:.1f} MB")
        print(
            f"  projects={stats['projects']} tasks={stats['tasks']} workers={stats['workers']} "
            f"messages={stats['messages']} artifacts={stats['artifacts']}"
        )
        print("  tasks by status: " + ", ".join(f"{k} {v}" for k, v in stats["tasks_by_status"].items()))
        print(
            f"  archivable now: {stats['archivable']}   archive: {stats['archive_files']} file(s), "
            f"{stats['archive_bytes'] / 1_000_000:.1f} MB"
        )
        return 0
    if args.state_command == "tidy":
        tidied = coordinator.tidy_decisions(args.project_id, dry_run=args.dry_run)
        _print_tidy(tidied)
        return 0
    result = coordinator.archive_tasks(
        args.task_id or None, dry_run=args.dry_run, reconcile=args.reconcile
    )
    verb = "would archive" if result["dry_run"] else "archived"
    print(f"{verb} {len(result['eligible'])} task record(s)")
    if result["refused"]:
        print(f"  not eligible: {', '.join(result['refused'][:8])}{' …' if len(result['refused']) > 8 else ''}")
    if result["archived"]:
        # An archived task takes its record with it; an item still
        # pointing at it has nothing left to decide.
        _print_tidy(coordinator.tidy_decisions())
    return 0


#: How long `pending --changes` remembers an item it has announced after the
#: item was last seen; one that returns within it is not news again.
PENDING_SEEN_TTL_SECONDS = 30 * 60


def _cmd_pending(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    # Deliberately narrow and deliberately silent. This is meant to run
    # on every turn, so anything it prints when nothing is wrong is
    # noise that trains the reader to skip it -- the same failure as an
    # attention list full of healthy workers. It prints four things: an
    # agent that asked a human and got no answer, a gate holding work
    # still, an outcome nobody has relayed yet, and a worker that has
    # stopped producing. Everything else waits to be asked for.
    # RECONCILE FIRST, because reporting is a push and a push can be
    # missed: a worker killed by the OS never reports anything, and its
    # record sat as `running` until a human happened to run `helm
    # watch`. Polling every worker whose process is gone settles those
    # here, so this check reflects what is TRUE rather than what was
    # reported -- and a task that died silently becomes a failure
    # decision on its own, without anybody noticing first.
    #
    # Cheap by construction: `poll_worker` on an already-settled worker
    # is a no-op, and the loop only touches workers still marked
    # running.
    with contextlib.suppress(HelmError, OSError):
        for entry in list(coordinator.store.load().get("workers", {}).values()):
            if entry.get("status") != "running":
                continue
            with contextlib.suppress(HelmError, OSError):
                coordinator.poll_worker(entry["id"])
    # A worker that died just now -- settled above or anywhere else -- tells
    # the lead that started it, once. It reported nothing, so nothing else
    # would, and a lead between turns waits on that report forever.
    with contextlib.suppress(HelmError, SafetyError, OSError), \
            contextlib.redirect_stdout(io.StringIO()):
        HerdrAdapter(coordinator).wake_leads_for_deaths()
    # `--changes` is the loop a session's monitor runs every few seconds, so
    # it is the beat the PR watch rides on when no watchdog is installed. The
    # watch bounds itself to one read per PR per interval and delivers to
    # leads, not here: this command still prints only what needs the
    # commander, and a gh that cannot read reaches this list as an owed line.
    if args.changes:
        with contextlib.suppress(Exception), contextlib.redirect_stdout(io.StringIO()):
            _pr_watch_pass(coordinator)

    # (recency, text): a gate raised two minutes ago must not sit
    # under a blocker from yesterday. The list is read top-down and the
    # top is the only part reliably read, so ordering by age is the
    # difference between surfacing something and burying it. Items with
    # no timestamp sort oldest -- they are the long-standing ones.
    # (recency, display, identity). The identity is the UNtruncated
    # text: --changes compares on it, and comparing truncated lines
    # lets a widening number look like a new item. Every append must
    # carry all three -- a 2-tuple here crashes the whole command,
    # which is the one command that must never fail silently.
    entries: list[tuple[str, str, str]] = []
    # Released and delivered, so the next move is the worker's action-start,
    # not the commander's. Listed apart from the asks and never counted as
    # one: an authorization the commander already gave, shown for hours as
    # waiting on them, is the list crying wolf.
    authorized: list[tuple[str, str, str]] = []
    for item in coordinator.open_escalations(None):
        glyph = _glyph_for(coordinator, item["project_id"]) if item["project_id"] else " "
        first = next(
            (line.strip() for line in item["text"].splitlines() if line.strip()), ""
        )
        if item.get("authorized_at"):
            stamp = str(item["authorized_at"])
            line = (
                f"{glyph} {item['project_id']} authorized, waiting on worker "
                f"{item['worker_id']} since {_age_label(stamp).strip()} "
                f"(task {item['task_id']}): {first[:80]}"
            )
            authorized.append((
                stamp,
                f"{_when_label(stamp)} {line}",
                f"{glyph} {item['project_id']} authorized, waiting on worker "
                f"{item['worker_id']} (task {item['task_id']}): {first}",
            ))
            continue
        stamp = str(item.get("at") or item.get("created_at") or "")
        # The NAME, not the generated key. A line reading "w-z04ead74c431
        # paused on push" makes the reader resolve an id before it means
        # anything, and six of those get skimmed -- which is how the one item
        # that needed answering gets missed. `open_escalations` already
        # resolved it against the task record; fall back to the key if it
        # somehow did not, because this command must never fail.
        who = item.get("name") or item["worker_id"]
        entries.append((
            stamp,
            f"{_when_label(stamp)} {glyph} {item['kind']} {who}: {first[:100]}",
            f"{glyph} {item['kind']} {who}: {first}",
        ))
    # A worker whose host says it sits at a prompt only a person can answer
    # (a folder-trust question, for one). Helm never answers another agent's
    # menu, so this is the commander's. Derived from the host each time, so
    # it leaves the list the moment the prompt is gone; the same pass keeps
    # each project's card in the host in step with what waits here.
    blocked: list[dict[str, Any]] = []
    # Any failure in a host is the host's: this command must never fail.
    with contextlib.suppress(Exception), contextlib.redirect_stdout(io.StringIO()):
        adapter = HerdrAdapter(coordinator)
        blocked = adapter.blocked_at_prompt()
        adapter.mirror_attention(blocked)
    for item in blocked:
        glyph = _glyph_for(coordinator, item["project_id"]) if item["project_id"] else " "
        line = (
            f"{glyph} {item['project_id']} — {item['name']} is waiting at a prompt "
            f"that needs you ({item['reason']}). Helm won't answer another agent's "
            "menu, so open its terminal and choose there."
        )
        entries.append(("", f"{_when_label('')} {line}", line))
    for item in coordinator.open_action_items(None):
        if item.get("kind") not in BLOCKING_GATE_KINDS:
            continue
        stamp = str(item.get("at") or "")
        entries.append((
            stamp,
            f"{_when_label(stamp)} {item['glyph']} {item['project_id']} GATE waiting: {item['text'][:100]}",
            f"{item['glyph']} {item['project_id']} GATE waiting: {item['text']}",
        ))
    # Owed but unrelayed outcomes. `mark_seen=False` matters: this runs
    # unattended, and a check that consumed what it reported would be
    # the exact hole this command exists to close.
    for update in coordinator.project_updates_for_watch(None, mark_seen=False):
        if update.get("kind") != "situation":
            continue
        # OWED reports only. This command is read unattended and its
        # whole value is that it changes when something needs the commander;
        # a routine progress line has nothing that ever clears it, so
        # including one makes the list permanently non-empty and every
        # future change look like the same old news.
        if not update.get("owed"):
            continue
        # Wider than the rest on purpose. A terminal report's payload is
        # usually at the END of the line -- a video id, a URL, a commit
        # -- so a 100-character cut removes exactly the part worth
        # reading and leaves something that looks like nothing was said.
        stamp = str(update.get("at") or "")
        entries.append((
            stamp,
            f"{_when_label(stamp)} {update['glyph']} {update['project_id']}: {update['text'][:220]}",
            f"{update['glyph']} {update['project_id']}: {update['text']}",
        ))
    # A request that reached a foreman and was never acted on. This is
    # derived, not marked: `pending_foreman_requests` asks whether the
    # foreman has spoken at all since the request arrived, so it cannot
    # drift and needs nothing written. It already existed and was
    # already correct -- but it was only ever read by `project status`,
    # which nobody runs on a turn, so an unacted instruction sat in the
    # record where no reader would meet it. Twice in one day a project
    # went quiet with its driver idle on a delivered message, and both
    # times the commander noticed before Helm did. Delivery is not
    # action, and this is the line that says so.
    # One snapshot for the whole sweep. Every helper below used to
    # reach the store itself -- `pending_foreman_requests` once per
    # project, the `foreman_for` inside it again, and `_glyph_for`
    # once per *request* -- so a root with a dozen projects re-parsed
    # tens of megabytes dozens of times to build a few lines of text.
    # Nothing here writes, so one read is all the sweep is entitled to.
    snapshot = coordinator.store.load()
    glyphs = {
        project["id"]: project_glyph(project.get("color", ""))
        for project in snapshot.get("projects", {}).values()
    }
    # Which live session owns each driving task, so a request can be checked
    # against the one that is meant to be acting on it.
    lead_of_task = {
        worker.get("task_id"): worker["id"]
        for worker in snapshot.get("workers", {}).values()
        if worker.get("status") == "running"
        and (snapshot.get("tasks", {}).get(worker.get("task_id")) or {}).get("role")
        == "foreman"
    }
    for project in coordinator.list_projects(data=snapshot):
        for request in coordinator.pending_foreman_requests(
            project["id"], data=snapshot
        ):
            # Young enough that it is still queued rather than ignored. The
            # record keeps it either way -- `helm project status` shows it to
            # the driver immediately, which is how the driver reads it at all.
            # This is the ATTENTION list, and it is for what has gone wrong.
            if _age_seconds(request.get("at")) < FOREMAN_REQUEST_GRACE_SECONDS:
                continue
            # AND STILL QUIET SINCE IT ARRIVED. The grace period fixed lines
            # firing at three seconds, but elapsed time is still a proxy: it
            # cannot tell a lead reading a long brief from one that never
            # started. Two leads handed a 563-line document and a ticket were
            # reported as "has not acted on" at three minutes while both were
            # writing output that second. A log still growing after the request
            # landed IS the lead acting on it, and it is directly observable,
            # so ask that instead of inferring from silence.
            lead_id = lead_of_task.get(request.get("task_id"))
            if lead_id and coordinator.worker_output_touched_at(lead_id) > (
                _epoch_of(request.get("at"))
            ):
                continue
            glyph = glyphs.get(project["id"], "")
            first = next(
                (line.strip() for line in request["text"].splitlines() if line.strip()),
                "",
            )
            stamp = str(request.get("at") or "")
            entries.append((
                stamp,
                f"{_when_label(stamp)} {glyph} {project['id']} task lead has not acted on: {first[:100]}",
                f"{glyph} {project['id']} task lead has not acted on: {first}",
            ))
    # An answer nobody has read is the stall this whole channel was
    # built to make visible: the note is a fact, its age is a fact,
    # and a worker that has not run one helm command in that long is
    # not acting on anything.
    for entry in list(snapshot.get("workers", {}).values()):
        if entry.get("status") != "running":
            continue
        age = coordinator.oldest_unread_inbox_age(entry["id"])
        if age is None or age < INBOX_UNREAD_STALL_SECONDS:
            continue
        glyph = glyphs.get(entry.get("project_id"), "")
        waited = f"{int(age) // 60}m" if age >= 60 else f"{int(age)}s"
        stamp = _dt.datetime.fromtimestamp(
            time.time() - age, _dt.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = (
            f"{glyph} {entry.get('project_id')}: message to {entry['id']} unread "
            f"for {waited} -- it has run no helm command since; check its session"
        )
        entries.append((stamp, f"{_when_label(stamp)} {line}", line))
    # A death no attempt could deliver: the lead that started the work is
    # still waiting on a report that will never come, and only you can tell it.
    with contextlib.suppress(HelmError, OSError):
        for untold in coordinator.untold_deaths():
            glyph = glyphs.get(untold.get("project_id"), "")
            what = "is unreachable" if untold["kind"] == "unreachable" else "died"
            if untold.get("lead_turns"):
                # A turns lead Helm could not reach has no runner, and an
                # answer to it would strand exactly as these attempts did.
                remedy = (
                    "its runner will not start, so an answer would strand too: "
                    "restart it with helm pending --heal, or stand the lead down with "
                    f"helm worker stop {untold['lead_id']}"
                )
            else:
                remedy = f"tell it with helm worker answer {untold['lead_id']}"
            line = (
                f"{glyph} {untold['project_id']}: {untold['role']} {untold['worker_id']} "
                f"{what} and its task lead {untold['lead_id']} was never told "
                f"({untold.get('attempts')} attempts) -- {remedy}"
            )
            stamp = untold.get("at") or ""
            entries.append((stamp, f"{_when_label(stamp)} {line}", line))
    for entry in coordinator.worker_health(liveness=_liveness_probe(coordinator)):
        if entry["verdict"] in HEALTHY_WORKER_VERDICTS:
            continue
        # Said once already, above, as the worker's move.
        if entry["verdict"] == "authorized-unspent" and authorized:
            continue
        # --heal acts only on the one verdict that is EVIDENCE rather
        # than inference: the process is gone. A stalled worker may be
        # thinking and an erroring one may recover; killing either on
        # a heuristic is how a healthy reviewer dies. Seven silent
        # foreman deaths in one day, each waiting on a human to
        # notice, are why the dead ones stop waiting.
        if getattr(args, "heal", False) and entry["verdict"] == "died":
            healed = _heal_dead_worker(coordinator, entry)
            if healed:
                entries.append((
                    _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z"),
                    healed[:220],
                    healed,
                ))
                continue
        glyph = _glyph_for(coordinator, entry["project_id"])
        idle = max(
            entry.get("output_idle_seconds") or 0.0,
            entry.get("reported_idle_seconds") or 0.0,
        )
        # A health verdict carries no timestamp, but it does carry its
        # own idleness -- so date it from that and it sorts among the
        # timestamped items correctly instead of falling to the bottom
        # as a block. Without this the list only claimed to be
        # newest-first.
        dated = (
            _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=idle)
        ).isoformat().replace("+00:00", "Z")
        entries.append((
            dated,
            f"{_when_label(seconds=idle)} {glyph} {entry['project_id']} "
            f"{entry['worker_id']} [{entry['verdict']}]: {entry['detail'][:80]}",
            f"{glyph} {entry['project_id']} {entry['worker_id']} "
            f"[{entry['verdict']}]: {entry['detail']}",
        ))
    # Knowledge that waits is knowledge nobody gets: a week unreviewed
    # and the proposals join the list, as one line, oldest first.
    with contextlib.suppress(HelmError, OSError):
        stale = coordinator.stale_learnings()
        if stale:
            oldest = stale[0]
            stamp = str(oldest.get("created_at") or "")
            line = (
                f"{len(stale)} learning proposal(s) waiting more than 7 days -- "
                "helm learning triage"
            )
            entries.append((stamp, f"{_when_label(stamp)} {line}", line))
    ordered = sorted(entries, key=lambda e: e[0], reverse=True)
    lines = [text for _at, text, _identity in ordered]
    authorized.sort(key=lambda e: e[0], reverse=True)
    if args.changes:
        ordered = ordered + authorized
        # Only what is NEW since the last --changes call. An unattended
        # watch that re-prints the whole list every poll buries the one
        # new line under things already read, and trains its reader to
        # skip it -- the same failure the list itself was built to fix.
        #
        # Compared with digits stripped, because a line carries elapsed
        # time ("quiet for 7481s") that differs on every poll: without
        # that, every health line reads as new, forever.
        #
        # The identity is built from the FULL text, never the truncated
        # display line. Truncating first reintroduces the bug by the
        # back door: when a counter grows from 994s to 1016s the line
        # gets one character longer, the cut lands one character
        # earlier, and the stripped tails differ -- so an unchanged
        # item announces itself again purely because a number got wider.
        #
        # Only ELAPSED TIMES are normalised, not every digit. Stripping
        # all of them also dissolved the worker id, whose digits are
        # most of what distinguishes one from another: two ids differing
        # only in where their digits sit reduced to the SAME key, so the
        # second worker's news was SUPPRESSED once the first had been
        # reported. That error runs the dangerous way -- a repeat is
        # noise, but a swallowed item is the silence this command exists
        # to prevent.
        def _key(text: str) -> str:
            return re.sub(r"\d+s\b", "Ns", text)

        # Remembered by when each was last seen, and forgotten only after
        # PENDING_SEEN_TTL_SECONDS. Replacing the memory with this pass's
        # list re-announced every item that flickered out for one pass -- a
        # lead's stall verdict blinking between stalled and driving read as
        # new news every time it came back.
        seen_file = coordinator.store.directory / "pending-seen.json"
        clock = time.time()
        previous: dict[str, float] = {}
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
            loaded = json.loads(seen_file.read_text())
            # The older format was a bare list of keys.
            previous = (
                {str(k): float(v) for k, v in loaded.items()}
                if isinstance(loaded, dict)
                else dict.fromkeys(map(str, loaded), clock)
            )
        remembered = {
            key: at for key, at in previous.items()
            if clock - at < PENDING_SEEN_TTL_SECONDS
        }
        fresh = [
            text
            for _at, text, identity in ordered
            if _key(identity) not in remembered
        ]
        remembered.update({_key(identity): clock for _at, _text, identity in ordered})
        # Atomic: two watch loops polling at once tore a plain write.
        with contextlib.suppress(OSError, SafetyError):
            _write_private_text(seen_file, json.dumps(remembered, sort_keys=True))
        for line in fresh:
            print(line.strip())
        return 0
    if entries:
        print(f"Commander, for your attention ({len(lines)}):")
        for line in lines:
            print(f"  {line}")
        print("  (helm status for detail; helm ack <project> once relayed)")
    if authorized:
        print(f"Already authorized, waiting on the worker ({len(authorized)}):")
        for _at, text, _identity in authorized:
            print(f"  {text}")
    return 0


def _cmd_ask(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.ask_command == "record":
        message = coordinator.record_commander_ask(
            args.reason,
            args.text,
            project_id=args.project_id,
            task_id=args.task_id,
        )
        scope = args.project_id or "no single project"
        print(f"Recorded a {args.reason} ask ({scope}) as {message['id']}")
        return 0
    counts = coordinator.commander_asks(args.project_id)
    print("Asked of the commander:")
    for reason, total in counts["recorded"].items():
        print(f"  {reason:<14} {total}")
    print(f"  {'recorded total':<14} {counts['recorded_total']}")
    print("Already proven by the record, needing nobody's honesty:")
    for name, total in counts["derived"].items():
        print(f"  {name:<20} {total}")
    if counts["recorded_total"] < counts["derived_total"]:
        # Said out loud rather than left for the reader to notice. A
        # rate computed from an under-recorded numerator is wrong in
        # the direction that flatters Helm, which is the direction
        # nobody checks.
        print(
            "\nRecorded asks are below what the record already proves, so "
            "the coordinator is not marking every ask. Treat any rate "
            "computed from the recorded figure as a lower bound."
        )
    return 0


def _cmd_ack(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    done = coordinator.acknowledge_updates(
        args.project_id, args.entry_ids or None
    )
    if not done:
        print("No owed reports were waiting to be acknowledged.")
        return 0
    print(f"Acknowledged {len(done)} report(s) as relayed:")
    for entry in done:
        first = next(
            (line.strip() for line in entry["text"].splitlines() if line.strip()),
            "",
        )
        print(f"  {entry['id']} {first[:96]}")
    return 0


def _cmd_watch(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    report = coordinator.sweep_workers(silence_seconds=args.silence)
    with contextlib.suppress(HelmError, SafetyError, OSError):
        for notice in HerdrAdapter(coordinator).wake_leads_for_deaths():
            print(
                f"{_glyph_for(coordinator, notice['project_id'])} {notice['project_id']} "
                f"{notice['role']} {notice['worker_id']} died; told its task lead "
                f"{notice['lead_id']} [{notice['outcome'] or 'in its inbox only'}]"
            )
    # A merged PR used to age as pr-open until somebody ran pr-sync
    # by hand. Read the remote here, at most once per task per
    # interval, and say what moved; a remote that cannot be reached
    # is skipped quietly, because an offline laptop is not news.
    #
    # The same read is the PR watch: a red check, a new review thread or a
    # changed decision is delivered to the task's lead as one message.
    with contextlib.suppress(HelmError, OSError):
        synced, delivered = _pr_watch_pass(coordinator)
        for line in delivered:
            print(line)
        if synced["checked"]:
            print(
                f"PR sync: {len(synced['checked'])} checked"
                + (f", merged: {', '.join(synced['merged'])}" if synced["merged"] else "")
                + (f", closed: {', '.join(synced['closed'])}" if synced["closed"] else "")
            )
            for task_id in synced["merged"]:
                with contextlib.suppress(HelmError, OSError):
                    _release_finished_space(coordinator, coordinator.inspect_task(task_id)["task"])
    # Residue a standing cleanup grant covers is shed here, and the
    # records that then hold nothing leave the live document.
    with contextlib.suppress(HelmError, OSError):
        swept = coordinator.sweep_residue_under_grants()
        if swept["cleaned"]:
            print(f"Cleanup under standing grant: {len(swept['cleaned'])} task(s)")
            for entry in swept["cleaned"]:
                print(f"  {entry['task_id']}: {entry['reason']} (grant {entry['grant_id']})")
            coordinator.archive_tasks([entry["task_id"] for entry in swept["cleaned"]])
        for entry in swept["skipped"]:
            print(f"  cleanup of {entry['task_id']} refused: {entry['reason']}")
    # Decisions about tasks that have moved on or left the live
    # document close here, so the list `watch` prints is only what a
    # human can still act on.
    with contextlib.suppress(HelmError, OSError):
        tidied = coordinator.tidy_decisions()
        if tidied["resolved"]:
            print(f"Closed {len(tidied['resolved'])} decision(s) nothing can act on")
    updates = coordinator.project_updates_for_watch()
    # A settled worker's pane is no longer evidence; leaving it open
    # makes the panel harder to read for no benefit.
    with contextlib.suppress(HelmError, OSError):
        adapter = HerdrAdapter(coordinator)
        released = adapter.release_finished_tabs()
        if released:
            print(f"Closed {len(released)} finished worker tab(s)")
        for project_id in adapter.close_finished_project_spaces():
            print(f"Closed the Herdr space for project {project_id}")
    if updates:
        print("Project updates:")
        for update in updates:
            glyph = f"{update['glyph']} " if update.get("glyph") else ""
            print(
                f"  {glyph}{update['project_id']}: "
                f"{str(update.get('text', ''))[:220]}"
            )
    if not report:
        print("No running workers.")
        return 0
    attention = 0
    for entry in report:
        # `driving` belongs here: a foreman waiting on a worker it
        # launched is doing its job, not failing. Left out, it fell to
        # the foreman branch below and every healthy driver was stamped
        # "nothing is driving it" -- so the one row that was fine read
        # exactly like the two that were genuinely down, and the whole
        # signal stopped being worth reading.
        healthy = entry["verdict"] in HEALTHY_WORKER_VERDICTS
        if healthy:
            mark = ""
        elif entry.get("role") == "foreman":
            # The foreman is what would have noticed the others. When
            # it is down, nothing is driving the project at all, and
            # that outranks any single stalled worker on the list.
            mark = "  <-- URGENT: this unit of work has no task lead; nothing is driving it"
        else:
            mark = "  <-- attention"
        if mark:
            attention += 1
        role = f"{entry['agent_id']}" + (
            " (task lead)" if entry.get("role") == "foreman" else ""
        )
        print(
            f"{_glyph_for(coordinator, entry['project_id'])} {entry['worker_id']} "
            f"[{entry['verdict']}] project={entry['project_id']} "
            f"task={entry['task_id']} agent={role}: {entry['detail']}{mark}"
        )
        if args.nudge and entry["verdict"] in {"stalled", "quiet"} and not entry["nudged_at"]:
            nudge = coordinator.nudge_worker(entry["worker_id"])
            with contextlib.suppress(HelmError, OSError):
                HerdrAdapter(coordinator).answer_worker(
                    entry["worker_id"], nudge["text"]
                )
            print(f"  nudged {entry['worker_id']} for a status push")
    # A non-zero exit lets a scheduled check page a human without
    # anyone reading the output.
    return 1 if attention else 0


def _cmd_pr(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    while True:
        synced, delivered = _pr_watch_pass(coordinator)
        for line in delivered:
            print(line, flush=True)
        for entry in synced.get("skipped") or []:
            print(f"  could not read the PR for task {entry['task_id']}: {entry['reason']}", flush=True)
        for task_id in synced.get("merged") or []:
            print(f"Pull request merged for task {task_id}", flush=True)
            with contextlib.suppress(HelmError, OSError):
                _release_finished_space(coordinator, coordinator.inspect_task(task_id)["task"])
        if args.once:
            if not (delivered or synced.get("skipped") or synced.get("merged")):
                read = len(synced.get("watched") or [])
                print(
                    f"Read {read} open pull request(s); nothing changed that a lead needs to hear."
                    if read else "No open pull request is due a look yet."
                )
            return 0
        time.sleep(max(5.0, args.interval))


def _cmd_route(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    # Root Helm's whole job for one input: identify the project,
    # make sure its one foreman is live, hand the request off, and
    # come straight back -- never wait for that foreman to act on
    # it. Ensuring the foreman only ever spawns (wait=False); the
    # handoff itself is a pane send-text plus Enter, not a call that
    # blocks on the foreman's own work. Neither step waits on what
    # the foreman does with the request, so this command never
    # becomes the thing that makes one busy project's input hold up
    # another project's -- independent of how long either step
    # itself happens to take.
    #
    # Truthful, not optimistic: the project's own decision to decline
    # a foreman is reported as exactly that, not folded into the
    # generic "could not start one" path used for an actual failure.
    coordinator.get_project(args.project_id)  # truthful "unknown project" first
    # Routing is the moment root touches this project, so it is the
    # moment to say what the project said while nobody was reading.
    # Printed before the hand-off: a request routed on top of an
    # unread "investigation complete" is usually the wrong request.
    _print_new_project_updates(
        coordinator,
        args.project_id,
        heading="Before routing -- new from this project since you last looked:",
        # Same filter as `status`, for a sharper reason: what a router
        # needs is what the project SAID, and a standing delivery
        # decision is neither new nor answerable here. Unfiltered, a
        # dozen identical decision lines pushed the foreman's actual
        # report off the top of the very output meant to prevent
        # routing on top of it -- observed, not hypothesised.
        skip_decisions=True,
    )
    if not coordinator.project_wants_foreman(args.project_id):
        raise HelmError(
            f'{args.project_id} has declined a task lead ("foreman": false in its '
            "own record or .helm/project.json); there is nothing for route to hand "
            "this request to. Appoint one explicitly with helm lead "
            f"{args.project_id} first if you want to route to it anyway."
        )
    # `--new` gives this request its OWN driver rather than queueing it behind
    # the project's existing one. One driver per project makes a single queue
    # with a single consumer: independent units of work wait on each other for
    # no reason, and a driver blocked on any one of them blocks the rest --
    # measured at twenty-two minutes with zero workers running while four
    # independent units waited. A driver per unit of work has no shared queue.
    #
    # It is opt-in rather than the default because seven call sites still read
    # `foreman_for` as "the" driver of a project, and flipping the default
    # before those are migrated would change what they answer rather than what
    # they do. See docs/task-lead.md.
    # A NAMED DRIVER IS ADDRESSED, not queued behind and not duplicated. A
    # follow-up -- "still blocked on the same thing" -- belongs to the driver
    # already doing that work, and the name is how it finds it. Without this
    # the request could only queue behind whichever driver answered first or
    # start one that has never heard of the work.
    addressed = args.ticket or ticket_of({"brief": args.text})
    named = (
        coordinator.driver_named(args.project_id, addressed)
        if addressed and not args.new_lead
        else None
    )
    started = None
    if named is not None:
        foreman = named
        # A follow-up to the lead named for this ticket hands it whatever
        # the root was driving on the ticket as well; a request routed to a
        # lead for work that still resolves to the root would report past it.
        coordinator.hand_root_work_to_lead(named["id"], ticket=addressed)
    elif args.new_lead or addressed:
        # A request that names its work and finds no driver for it is a NEW
        # unit of work, exactly as `--new` says outright. Falling through to
        # "the project's driver" handed it to whichever lead `foreman_for`
        # answered with -- another ticket's -- which then took up work it had
        # never been told about while the work's own name went unanswered.
        #
        # Take the record `_start_foreman` returns rather than re-reading
        # `foreman_for` afterwards: with more than one driver live, "the"
        # driver of a project is not a question with one answer, and the
        # request must reach the driver this call just appointed for it.
        started = _start_foreman(
            coordinator, args.project_id, herdr=args.herdr,
            command=args.worker_command_text, agent=args.agent,
            model=args.model, request=args.text, ticket=addressed or None,
            hand_off=True,
        )
        foreman = started["worker"]
        _print_presentation_note(foreman)
    else:
        existing = coordinator.foreman_for(args.project_id)
        if existing is None:
            started = _ensure_foreman(
                coordinator, args.project_id, herdr=args.herdr,
                command=args.worker_command_text, agent=args.agent,
                model=args.model,
                # The request goes into the brief this appointment composes,
                # so a foreman started by this very call comes up already
                # holding it rather than hoping to read it afterwards.
                request=args.text,
            )
            # The worker this call appointed, never a re-read: a re-read
            # answers "some driver of this project", which is not the
            # question once more than one can be live.
            foreman = started["worker"] if started is not None else None
        else:
            foreman = existing
    if foreman is None:
        raise HelmError(
            f"{args.project_id} has no live task lead to route to; appointing one "
            "failed -- see the message above for why"
        )
    # Record first, always, while the worker is still whatever it
    # currently is: the request is part of the project's durable
    # record whether or not a presentation surface can deliver it,
    # the same guarantee `helm worker answer` gives a worker's
    # reply. This is safe to do before checking reachability
    # because `record_worker_message` no longer touches this
    # worker's `last_reported_at` for an `answer` push -- that field
    # is the worker's own liveness signal, and an outbound message
    # Helm is delivering is not evidence the worker is alive, let
    # alone that it received it. Recording after the reachability
    # check would instead let `session_reachable`'s own
    # reconciliation of a dead Herdr pane (it settles the worker to
    # "failed" -- the strongest evidence available that the session
    # is over) run first and leave no running worker left to record
    # onto, silently dropping the request while still saying
    # "recorded". Recording first closes that gap: the request
    # survives in the durable record regardless of what
    # reachability turns out to be.
    task = coordinator.record_worker_message(
        foreman["id"], "answer", args.text, payload={"via": "route"}
    )
    # Reachability is checked after recording, and is unaffected by
    # having just recorded: `session_reachable` asks whether there
    # is a live Herdr pane, with a provider that confirms it, for
    # this worker right now -- not whether it has spoken recently.
    # It is correct for a plain-process foreman too (no `helm herdr`
    # input channel to send into at all) and for a foreman mid-task
    # or quietly idle (both reachable, neither is what this checks).
    # A foreman appointed by this very call is a separate case,
    # handled below via `started is not None` -- its process was
    # just spawned and cannot have a ready pane yet regardless of
    # what `session_reachable` would say.
    reachable = started is None and HerdrAdapter(coordinator).session_reachable(
        foreman["id"]
    )
    if started is not None:
        # A foreman appointed this call cannot have a ready pane yet
        # -- the agent process was just spawned and has not had time
        # to start reading, let alone attach a shell it can accept
        # text into. Sending into it now is a race that would either
        # be silently swallowed by a not-yet-listening pane or wedge
        # ahead of the agent's own startup output; either way a
        # "delivered" claim here would be false. The record above is
        # what makes the request survive regardless: the foreman's
        # own brief-time status read (`foreman_brief`,
        # `helm project status`) surfaces it once it comes up.
        print(
            f"{_glyph_for(coordinator, args.project_id)} {args.project_id} routed to "
            f"newly appointed task lead {_lead_label(coordinator, foreman)} "
            f"task={task['id']} "
            "[recorded, and written into the brief this appointment composed; the "
            "task lead is still starting and comes up holding the request, "
            "not a live pane send]"
        )
        return 0
    if not reachable:
        # A live worker record with nothing that can actually
        # receive text: a plain-process foreman with no Herdr pane
        # at all, or a Herdr pane the provider says is gone or was
        # closed by hand. Neither is "unhealthy" in the sense
        # `worker_health` reports (a busy or quietly idle foreman
        # is not that), so this checks reachability directly rather
        # than reusing that verdict. Never claim a delivery that
        # could not have happened; one foreman per project is
        # preserved -- this does not stop or replace it, only says
        # how to if that is wanted.
        print(
            f"{_glyph_for(coordinator, args.project_id)} {args.project_id} routed to "
            f"task lead {_lead_label(coordinator, foreman)} task={task['id']} "
            "[recorded only; its task lead has no reachable session to send into -- "
            "either a plain process with no input channel, or its Herdr pane is gone. "
            f"Replace it with: helm worker stop {foreman['id']} --reason \"...\" "
            f"&& helm lead {args.project_id}]"
        )
        return 0
    delivered = False
    with contextlib.suppress(HelmError, OSError):
        delivered = HerdrAdapter(coordinator).answer_worker(foreman["id"], args.text)
    print(
        f"{_glyph_for(coordinator, args.project_id)} {args.project_id} routed to "
        f"task lead {_lead_label(coordinator, foreman)} task={task['id']} "
        f"[{'delivered' if delivered else 'recorded only; the send itself failed'}]"
    )
    return 0


def _cmd_foreman(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    # `--new` says this appointment is for a separate unit of work, so "the
    # project already has one" is not an answer to it. Without that escape,
    # a project's first driver was also its last: every later unit of work
    # queued behind it, which is the single-consumer queue the per-task driver
    # exists to remove. See docs/task-lead.md.
    existing = None if args.new_lead else coordinator.foreman_for(args.project_id)
    if existing is not None:
        # One project, one foreman: a second driver is worse than none.
        # But "already has one" must never become a dead end -- a
        # foreman whose pane was closed by hand still reads as running,
        # and without a way out that project could never be given
        # another driver. So say how to replace it.
        health = {
            entry["worker_id"]: entry for entry in coordinator.worker_health(liveness=_liveness_probe(coordinator))
        }.get(existing["id"], {})
        verdict = health.get("verdict", "unknown")
        print(
            f"{_glyph_for(coordinator, args.project_id)} {args.project_id} already has "
            f"a task lead: {_lead_label(coordinator, existing)} [{verdict}] "
            f"task={existing['task_id']}"
        )
        if verdict not in {"healthy", "starting", "reported"}:
            print(
                f"  It is not driving anything. Replace it with: "
                f"helm worker stop {existing['id']} --reason \"...\" "
                f"&& helm lead {args.project_id}"
            )
        # Asked by ticket, and the lead already here is the one named for
        # it: the root's work on that ticket is handed to it all the same.
        named = coordinator.driver_named(args.project_id, args.ticket) if args.ticket else None
        if named is not None:
            handed = coordinator.hand_root_work_to_lead(named["id"], ticket=args.ticket)
            if handed:
                print(f"  It now drives {', '.join(handed)}, which you were driving yourself")
        return 0
    task = coordinator.create_foreman_task(
        args.project_id, agent=args.agent, model=args.model, effort=args.effort,
        request=args.brief, ticket=args.ticket,
    )
    if args.herdr:
        worker = HerdrAdapter(coordinator).launch_task(
            task["id"], args.worker_command_text, wait=False
        )
        mode = _launch_mode(worker, "process fallback (Herdr unavailable)")
    else:
        worker = coordinator.launch_worker(
            task["id"], args.worker_command_text, wait=False
        )
        mode = "process (--no-herdr)"
    # Named for a ticket, it drives the root's work on that ticket from now
    # on: this command is the deliberate hand-off.
    handed = (
        coordinator.hand_root_work_to_lead(worker["id"], ticket=args.ticket)
        if args.ticket else []
    )
    print(
        f"{_glyph_for(coordinator, args.project_id)} {args.project_id} task lead "
        f"{task_name(task, fallback=worker['id'])} ({worker['id']}) "
        f"[{worker['status']}] task={task['id']} mode={mode} "
        f"agent={worker.get('agent_id', 'default')}"
    )
    if handed:
        print(f"  It now drives {', '.join(handed)}, which you were driving yourself")
    if not coordinator.project_wants_foreman(args.project_id):
        # Started by hand for a project that has not declared one:
        # say so, because nothing will reappoint it after it exits.
        print(
            '  This project does not declare a foreman. Add "foreman": true to its '
            ".helm/project.json to have Helm appoint one itself."
        )
    # Say what it cannot do, every time. A driver that looks like a
    # coordinator is the one mistake this command can cause.
    print(
        "  It drives this project's loops. It cannot approve, merge, push, "
        "publish, delete, or grant a standing approval -- those stay here."
    )
    return 0


def _cmd_board(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator, store = ctx.coordinator, ctx.store
    projects = coordinator.board()
    destination = Path(args.out) if args.out else store.directory / "board.html"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        _board_html(projects, __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M")),
        encoding="utf-8",
    )
    shown = sum(len(p["tasks"]) for p in projects)
    print(f"Board written: {destination}  ({shown} task(s) across {len(projects)} project(s))")
    if args.open_it:
        subprocess.run(["open", str(destination)], check=False)
    return 0


def _cmd_reflect(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    print(_json(coordinator.reflection_evidence(args.hours)))
    return 0


def _cmd_tail(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    for line in coordinator.worker_output(args.worker_id, args.lines):
        print(line)
    return 0


def _cmd_approval(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.approval_command == "grant":
        granted = coordinator.grant_approval(
            args.action, project_id=args.project_id, note=args.note, stale_days=args.stale_days,
        )
        scope = granted["project_id"] or "all projects"
        print(f"Granted {granted['id']}: {granted['action']} for {scope}")
        # A standing approval is the one place a later action happens
        # without anyone being asked, so say plainly what changed.
        print(
            f"  Helm may now {granted['action']} for {scope} without asking again. "
            f"Withdraw it with: helm approval revoke {granted['id']}"
        )
    elif args.approval_command == "revoke":
        revoked = coordinator.revoke_approval_grant(args.grant_id, args.note)
        print(f"Revoked {revoked['id']}: {revoked['action']} for {revoked['project_id'] or 'all projects'}")
    elif args.approval_command == "release":
        task = coordinator.release_task_hold(
            args.task_id,
            action=args.action,
            note=args.note,
            grant_id=args.grant_id,
            confirm=args.confirm,
        )
        hold = task.get("hold") or {}
        authorization = hold.get("authorization") or {}
        snapshot = authorization.get("snapshot") or hold.get("snapshot") or {}
        worker_id = hold.get("worker_id", "")
        message = args.text or (
            f"Approved: {args.action}. The commander authorized exactly this"
            + (f" ({args.note})" if args.note else "")
            + ". Run `helm worker action-start "
            f"{worker_id}` immediately before you act -- it checks the approval "
            "against the state that was approved and spends it once -- then do "
            "it and report the outcome with --type result."
        )
        # Delivery is its own fact. The decision is already recorded and
        # the task stays paused until the session itself acknowledges by
        # spending the ticket, so a failed delivery is a retry rather
        # than an authorization nobody received.
        delivered = ""
        with contextlib.suppress(HelmError, OSError):
            adapter = HerdrAdapter(coordinator)
            if adapter.session_reachable(worker_id):
                delivered = adapter.answer_worker(worker_id, message)
        if delivered:
            # Recorded only when it actually arrived, so the escalation
            # stays open while nobody has been told.
            with contextlib.suppress(HelmError, OSError):
                coordinator.record_worker_message(
                    worker_id, "answer", message,
                    payload={"via": "approval-release"},
                )
            with contextlib.suppress(HelmError, OSError):
                coordinator.mark_hold_delivered(args.task_id, delivered=True)
        # SAY WHICH IT WAS. "delivered" was doing two jobs: it read as "the
        # worker has it" and meant "handed to the transport". A turns worker's
        # message is the prompt its NEXT turn opens with, so nothing has been
        # received yet -- and the operator, told `[delivered]`, then met a
        # watch line a minute later saying the opposite.
        arrival = {
            "typed": "delivered: the session took it",
            "turned": "queued as the prompt its next turn opens with",
            "nudged": "queued; the session was pointed at its inbox",
            "pinged": "queued; its host delivered a wake pointing at its inbox",
            "watched": "queued; a live watch on its inbox will wake it",
        }.get(str(delivered), "NOT delivered")
        print(
            f"Authorized {args.action} for task {task['id']} [{task['status']}] "
            f"worker={worker_id} [{arrival}]"
        )
        if authorization.get("grant_id"):
            print(f"  Authority: standing grant {authorization['grant_id']}")
        else:
            print(
                f"  Authority: explicit confirmation "
                f"({(authorization.get('authority') or {}).get('mode', 'session')})"
            )
        if snapshot.get("scope") == "workspace":
            # The artifact count is deliberately NOT here. It was, and it
            # said the authorization covered something it does not: filing
            # evidence while waiting then read as "the work changed", which
            # cancelled the approval the worker was waiting on. Saying the
            # binding is narrower than it is would be the same fault in the
            # other direction, so this names exactly what refuses.
            print(
                f"  Bound to {snapshot.get('branch')} @ "
                f"{(snapshot.get('revision') or '')[:12]} plus its index, "
                f"working tree and {len(snapshot.get('untracked', []))} untracked "
                "file(s); any change to those refuses at action-start. Filing an "
                "artifact does not."
            )
        elif snapshot.get("scope") == "subject":
            # A lead's request bound to the task it is about. Saying "no
            # worktree to bind" here told the commander the push was unbound
            # when it was bound to exactly the branch being pushed.
            print(
                f"  Bound to task {snapshot.get('subject_task_id')}'s "
                f"{snapshot.get('branch')} @ {(snapshot.get('branch_tip') or '')[:12]} "
                f"plus its index, working tree and "
                f"{len(snapshot.get('untracked', []))} untracked file(s); any "
                "change to those refuses at action-start."
            )
        else:
            print(
                "  No worktree to bind: this task holds no branch of its own, so "
                "only the project root's HEAD "
                f"{(snapshot.get('revision') or '')[:12]} is bound"
            )
        if delivered:
            print(
                "  The task stays paused until the worker spends it with "
                f"helm worker action-start {worker_id}"
            )
        else:
            print(
                "  Nothing was delivered and nothing is spent. Retry with the "
                f"same command (helm approval release {args.task_id} --action "
                f"{args.action} --confirm), or repair the task with "
                f"helm approval repair {args.task_id} if its session is gone."
            )
            return 1
    elif args.approval_command == "repair":
        # Provider evidence, gathered here: core never talks to a
        # presentation service and must not guess a session is alive.
        live = False
        with contextlib.suppress(HelmError, OSError):
            adapter = HerdrAdapter(coordinator)
            hold = coordinator.hold_worker_id(args.task_id)
            live = bool(hold) and adapter.session_reachable(hold)
        repaired = coordinator.repair_task_hold(
            args.task_id, session_live=live, note=args.note
        )
        print(
            f"Repaired task {repaired['task_id']}: {repaired['outcome']}"
            + (
                f" (hold {repaired['hold']['id']} waiting on "
                f"{repaired['hold']['action']})"
                if repaired.get("hold")
                else ""
            )
        )
        if repaired["outcome"] == "abandoned":
            print(
                "  Its session is gone, so nothing could be authorized into it. "
                "The task is failed: its log is the evidence, and it can now be "
                f"cleaned up with helm task cleanup {repaired['task_id']}."
            )
        elif repaired["outcome"] == "restate-requested":
            print(
                "  The recorded request named no usable action. The live worker "
                "has been asked to re-report it with --action."
            )
        else:
            print(
                "  Authorize it with: helm approval release "
                f"{repaired['task_id']} --action {repaired['hold']['action']} --confirm"
            )
    elif args.approval_command == "check":
        covering = coordinator.approval_grant_for(args.action, args.project_id)
        scope = args.project_id or "all projects"
        if covering is None:
            print(f"No standing approval covers {args.action} for {scope}; ask the user.")
            return 1
        print(
            f"{covering['id']} covers {args.action} for "
            f"{covering['project_id'] or 'all projects'}: {covering['note']}"
        )
    else:
        _print_approval_grants(coordinator, include_revoked=args.include_revoked)
    return 0


def _cmd_feedback(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.feedback_command == "accept":
        record = coordinator.accept_feedback(args.feedback_id)
        print(
            f"Accepted {record['id']} on task {record.get('task_id')} as your own words. "
            "It steers the work; it approves nothing."
        )
    return 0


def _cmd_gate(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.gate_command == "propose":
        task = coordinator.propose_gate(args.task_id, args.gate_type, args.text)
        print(
            f"Proposed the {args.gate_type} gate on task {task['id']}; "
            "waiting on the commander: helm gate decide "
            f"{task['id']} --type {args.gate_type} --confirm|--skip"
        )
        shortfalls = ((task.get("gates") or {}).get(args.gate_type) or {}).get("shortfalls") or []
        if shortfalls:
            print(
                "  The commander will see this proposal as thin: "
                + "; ".join(shortfalls)
                + ". Add a `Done means:` line and an `Out of scope:` line and propose again."
            )
    else:
        task = coordinator.decide_gate(
            args.task_id, args.gate_type,
            confirm=args.confirm, skip=args.skip, note=args.note,
        )
        verb = "Skipped" if args.skip else "Confirmed"
        print(f"{verb} the {args.gate_type} gate on task {task['id']}")
        shortfalls = ((task.get("gates") or {}).get(args.gate_type) or {}).get("shortfalls") or []
        if shortfalls and args.confirm:
            print(f"  (confirmed thin: {'; '.join(shortfalls)})")
        # And TELL the foreman. A gate is the one thing a foreman is
        # explicitly instructed to stop and wait for, and the decision
        # was recorded where only a poll would find it -- so a
        # confirmed gate left the agent sitting idle, indefinitely,
        # having done nothing wrong. Two foremen on two projects
        # stalled that way in one session. Delivery is best-effort:
        # the decision is already durable, and a foreman that cannot
        # be reached still finds it in `helm project status`.
        notice = (
            f"Helm: the commander {verb.lower()} your {args.gate_type} gate"
            f" on task {task['id']}."
            + (f" Note: {args.note}" if args.note else "")
            + (
                " Proceed."
                if not args.skip
                else " It was skipped, not confirmed -- do not treat that as "
                "approval of the contract as proposed."
            )
        )
        delivered = False
        live = None
        with contextlib.suppress(HelmError, OSError):
            live = next(
                (
                    worker
                    for worker in coordinator.store.load()
                    .get("workers", {})
                    .values()
                    if worker.get("task_id") == task["id"]
                    and worker.get("status") == "running"
                ),
                None,
            )
            if live is not None:
                delivered = bool(
                    HerdrAdapter(coordinator).answer_worker(live["id"], notice)
                )
        if not delivered:
            # Two very different failures were being reported in one
            # soft sentence. A live agent that merely could not be
            # reached will find the decision by polling; a session that
            # has ENDED never will, and the gate is bound to that
            # task's row -- so a replacement task lead re-proposes and
            # the decision just made is spent on nothing. That case
            # needs a different next command, and it needs to be hard
            # to miss: an agent waiting on a gate that answers into a
            # dead session stalls the project until a human notices.
            if live is not None:
                print(
                    "  Not delivered into a live session. The decision is "
                    "recorded; the task lead will see it in helm project "
                    "status, or route it a message to move it along."
                )
            else:
                project_id = task.get("project_id") or "<project>"
                print(
                    "  NOT DELIVERED -- no live session holds this task, so "
                    "nothing is waiting on the decision you just made."
                )
                print(
                    "  The decision is recorded on the task and stays "
                    "recorded. But the gate is bound to THIS task, so a "
                    "replacement task lead starts a new task and proposes "
                    "its gates again; do not read this decision as "
                    "already spent on the work."
                )
                print(
                    f"  Revive the task lead: helm lead {project_id} "
                    "(replace a stale one first with helm worker stop "
                    "<worker-id> --reason \"...\")."
                )
    return 0


def _cmd_authority(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    if args.authority_command == "init":
        # Generated here, written 0600, and never printed: a capability
        # read out into a transcript has already left the machine.
        path = coordinator.configure_authority(secrets.token_urlsafe(48))
        print("This root now requires an authorization capability.")
        print(f"  Written to {path} (0600). Its value is never printed.")
        print(f'  Load it into your own shell: export {AUTHORITY_ENV}="$(cat {path})"')
        print(
            "  Then remove the file if you like. No agent Helm starts can "
            "inherit it: the worker environment is an allowlist."
        )
    else:
        configured = bool(coordinator._authority_hash())
        present = bool(os.environ.get(AUTHORITY_ENV))
        print(
            "Protected commands here require a capability"
            if configured
            else "Protected commands here are guarded by session role only"
        )
        print(f"  capability configured: {'yes' if configured else 'no'}")
        print(f"  capability present in this session: {'yes' if present else 'no'}")
        if not configured:
            print(
                "  Set one up with helm authority init. Without it, a process "
                "that is neither marked nor descended from a worker is treated "
                "as the root."
            )
    return 0


def _cmd_review(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    outcome = HerdrAdapter(coordinator).run_review_cycle(
        args.task_id,
        reviewer_agent=args.reviewer_agent,
        reviewer_model=args.reviewer_model,
        reviewer_effort=args.reviewer_effort,
        rounds=args.rounds,
        timeout=args.timeout,
        skill_set=args.skill_set,
    )
    print(
        f"Review of {outcome['task_id']}: {outcome['verdict']} "
        f"(author={outcome['author_agent']} reviewer={outcome['reviewer_agent']} "
        f"independence={outcome['independence']})"
    )
    print(f"  {outcome['reviewer_reason']}")
    if outcome.get("review_method") and outcome["review_method"] != NO_SKILL_SET:
        if outcome.get("review_method_applied"):
            print(f"  review method: {outcome['review_method']}")
        else:
            print(
                f"  review method: {outcome['review_method']} requested, not applied: "
                f"{outcome.get('review_method_note') or 'no reviewer launched'}"
            )
        if outcome.get("review_scratch_note"):
            print(f"  review scratch: none, {outcome['review_scratch_note']}")
    for entry in outcome["rounds"]:
        # Say where a verdict came from when it did not come the
        # normal way: a pane read is a recovery, not the record.
        recovered = (
            "  (recovered from the reviewer's output; its report never reached Helm)"
            if entry.get("source") == "output"
            else ""
        )
        print(f"  round {entry['round']}: {entry['verdict']}{recovered}")
        if entry.get("text"):
            print(f"    {entry['text'][:400]}")
    # Unresolved means an objection still stands; a human decides.
    return 0 if outcome["verdict"] == "approved" else 1


def _cmd_inspect(ctx: _Context, args: argparse.Namespace) -> int | None:
    coordinator = ctx.coordinator
    _print_inspect(coordinator.inspect_task(args.task_id))
    return 0


# Every command the parser accepts except `doctor`, which `main` dispatches
# before the role check; a guard test keeps the two lists in step.
_COMMANDS: dict[str, Callable[[_Context, argparse.Namespace], int | None]] = {
    "init": _cmd_init,
    "run": _cmd_run,
    "project": _cmd_project,
    "task": _cmd_task,
    "worker": _cmd_worker,
    "learning": _cmd_learning,
    "learn": _cmd_learning,
    "agent": _cmd_agent,
    "prefs": _cmd_prefs,
    "herdr": _cmd_herdr,
    "status": _cmd_status,
    "skills": _cmd_skills,
    "guide": _cmd_guide,
    "domain": _cmd_domain,
    "watchdog": _cmd_watchdog,
    "eval": _cmd_eval,
    "adopt": _cmd_adopt,
    "ledger": _cmd_ledger,
    "state": _cmd_state,
    "pending": _cmd_pending,
    "ask": _cmd_ask,
    "ack": _cmd_ack,
    "watch": _cmd_watch,
    "route": _cmd_route,
    "pr": _cmd_pr,
    # `lead` is the name; `foreman` is kept for one release so a script, a
    # habit or an older brief does not break on the day the word changed.
    "lead": _cmd_foreman,
    "foreman": _cmd_foreman,
    "board": _cmd_board,
    "reflect": _cmd_reflect,
    "tail": _cmd_tail,
    "approval": _cmd_approval,
    "gate": _cmd_gate,
    "feedback": _cmd_feedback,
    "authority": _cmd_authority,
    "review": _cmd_review,
    "inspect": _cmd_inspect,
}


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # The runner is an internal child process. Keep it out of the public
    # command help so worker commands cannot accidentally depend on it.
    if raw_argv and raw_argv[0] == "_worker-runner":
        runner_parser = argparse.ArgumentParser(prog="helm _worker-runner")
        runner_parser.add_argument("--config", required=True)
        runner_parser.add_argument("--detach", action="store_true")
        # What a runner in a Herdr pane reports to Herdr's agents view.
        runner_parser.add_argument("--presence-agent", default="")
        runner_parser.add_argument("--presence-role", default="")
        runner_parser.add_argument("--presence-ticket", default="")
        runner_args = runner_parser.parse_args(raw_argv[1:])
        if runner_args.detach:
            _detach_runner()
        return _worker_runner(
            runner_args.config,
            presence={
                "agent": runner_args.presence_agent,
                "role": runner_args.presence_role,
                "ticket": runner_args.presence_ticket,
            },
        )
    parser = _build_parser()
    args = parser.parse_args(raw_argv)
    try:
        store, helm_root = _store_for_args(args)
        coordinator = Coordinator(store)
        _name_root_tab(coordinator)
    except (
        HelmError,
        OSError,
        subprocess.SubprocessError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ) as exc:
        # A state file Helm cannot open is precisely the condition doctor
        # exists to name, and every command opens the store before dispatch --
        # so without this, the one case that most needs a report got a bare
        # exit 2 and no output at all. The checks that need no store still run.
        if args.command == "doctor":
            return _emit_doctor(
                args,
                doctor_module.report_unopenable_state(
                    _doctor_root(args), str(exc), args.doctor_project
                ),
            )
        print(f"helm: {exc}", file=sys.stderr)
        return 2
    try:
        # Dispatched ahead of the role check on purpose. Doctor authorizes
        # nothing and is open to every caller, so the check is a no-op for it --
        # but it reads the state to identify the caller, and a root whose state
        # will not open is exactly the root doctor was run to diagnose.
        if args.command == "doctor":
            return _doctor_command(coordinator, helm_root, args)

        _print_agent_inbox(coordinator, args)
        refusal = _authority_refusal(coordinator, args)
        if refusal is not None:
            print(f"helm: {refusal}", file=sys.stderr)
            return 2

        handler = _COMMANDS.get(args.command)
        if handler is None:
            parser.error("unknown command")
        # One function per command, looked up in a table, each returning the
        # exit status. A handler that returns nothing succeeded.
        outcome = handler(_Context(coordinator, store, helm_root), args)
        return 0 if outcome is None else outcome
    except (HelmError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        print(f"helm: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
