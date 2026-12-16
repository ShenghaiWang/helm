"""Appointing, briefing and standing down a project's one foreman.

A mixin over `CoordinatorBase`, split out of `status` -- which had grown to
cover seven of these at once. Moved verbatim; it imports nothing from
`helm.core`.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import re
import shlex
import time
from typing import Any

from ..errors import HelmError, SafetyError
from ..naming import task_name, ticket_of, title_of
from ..paths import canonical
from ..values import (
    FOREMAN_DOMAIN,
    FOREMAN_RULES,
    SAFE_TEXT_LIMIT,
    newest,
    _TERMINAL_WORKER_TASK_STATES,
    _dt_now,
    _parse_iso,
    now,
    spill_text,
)

#: Work past the point of needing a driver: delivered, or dropped on purpose.
_DELIVERED_OR_DROPPED = {"merged", "pr-merged", "discarded"}


class ForemenMixin:
    def driver_of_task(
        self, task_id: str, *, data: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """The live driver that authorized this task, if one can be named.

        With one driver per project "the project's driver" and "this task's
        driver" are the same record, so nobody had to distinguish them. With a
        driver per unit of work they diverge, and the difference matters most
        exactly where it is least visible: a worker's terminal report is
        pushed to its driver, and a report delivered to the WRONG driver is
        read as news about work that driver never started.

        A gate binding is one piece of evidence of ownership. A driver
        spends its confirmed gate pair on the task it creates, which records
        that task under `gates.bound_task_id` and, once the pair is
        re-proposed, under `gates.spent`. So the driver that spent a pair on
        this task is the driver that created it.

        A task WITH a binding whose driver is gone has no driver, and says so.
        That is the whole point: falling through to the project's driver there
        would report a dead driver's orphaned work as covered, which is how a
        finished task sits unadvanced while every component reports correctly.

        A gate binding is not the only evidence, and on its own it missed the
        commonest task of all: a reviewer is created read-only, spends no
        gate, and so fell through to "the project's driver" -- the FIRST
        running lead in the project. Review verdicts for one ticket were
        delivered into another ticket's lead while the lead that asked for
        the review sat idle with nothing queued. So, in order: the agent that
        created the task, recorded at creation as `created_by`; for a
        reviewer, the driver of the task it reviews; then the gate binding.
        Whichever names a driver decides, live or not -- a known driver that
        is gone has no stand-in.

        A task with no evidence at all is a different case -- the root
        created it, or it predates the mechanism -- and for that the project's
        driver is the honest answer; `driver_resolution` says when that is
        the answer given.
        """
        return self.driver_resolution(task_id, data=data)[0]

    def driver_resolution(
        self, task_id: str, *, data: dict[str, Any] | None = None, _depth: int = 0
    ) -> tuple[dict[str, Any] | None, str]:
        """`driver_of_task`, plus which evidence named it.

        The second value is `adopted`, `creator`, `reviewed`, `gate`,
        `project` (no evidence: the project's first live driver, a guess the
        caller should record) or `none`.
        """
        data = data if data is not None else self.store.load()
        task = data.get("tasks", {}).get(task_id)
        if task is None:
            return None, "none"
        workers = data.get("workers", {})
        driver, how = self._lead_evidence(task_id, task, data, workers, _depth)
        # The root drives a task it created, and one it took over from a lead
        # it stood down. It is not a worker record, so it answers with no
        # session and the kind `root`. A live lead named by evidence on the
        # task still outranks it -- the one that adopted or created it -- but
        # a dead lead's claim and the project-level guess do not: those are
        # exactly what made the root's own work read as orphaned.
        if task.get("driven_by") == "root" and (driver is None or how == "project"):
            return None, "root"
        return driver, how

    def _lead_evidence(
        self,
        task_id: str,
        task: dict[str, Any],
        data: dict[str, Any],
        workers: dict[str, Any],
        _depth: int,
    ) -> tuple[dict[str, Any] | None, str]:
        """`driver_resolution` before the root was a driver: lead evidence only."""
        # whatever created it: the watchdog records the hand-over, and
        # without the record the same orphan read as driverless again on
        # every pass and was handed to a new lead each time.
        adopter_id = str(task.get("adopted_by") or "")
        if adopter_id:
            adopter = workers.get(adopter_id) or {}
            return self._live_session_of(data, adopter, adopter.get("task_id")), "adopted"
        creator_id = str(task.get("created_by") or "")
        creator = workers.get(creator_id) or {}
        # The lead TASK that created this one, not only the session it was in.
        # A lead task continued with a replacement session is the same lead,
        # and its children are still its own; reading only the first session
        # left every one of them with no driver the moment it was replaced.
        creator_task_id = str(task.get("created_by_task") or creator.get("task_id") or "")
        if creator_task_id:
            creator_task = data.get("tasks", {}).get(creator_task_id) or {}
            # A lead that created the task drives it. A plain worker that
            # created one is not a driver; its own driver is, one hop up.
            if creator_task.get("role") == "foreman":
                return self._live_session_of(data, creator, creator_task_id), "creator"
            if _depth < 3 and creator_task.get("id") and creator_task.get("id") != task_id:
                driver, how = self.driver_resolution(
                    creator_task["id"], data=data, _depth=_depth + 1
                )
                # The root's work stays the root's one hop down: read as
                # "creator" it would be a driverless task to the watchdog.
                if how == "root":
                    return None, "root"
                if how != "project":
                    return driver, "creator"
        reviewed = str(task.get("reviews") or "")
        if reviewed and reviewed != task_id and _depth < 3:
            driver, how = self.driver_resolution(reviewed, data=data, _depth=_depth + 1)
            if how == "root":
                return None, "root"
            if how != "project":
                return driver, "reviewed"
        project_id = task.get("project_id")
        bound = False
        for candidate in data.get("tasks", {}).values():
            if candidate.get("role") != "foreman" or candidate.get("project_id") != project_id:
                continue
            gates = candidate.get("gates") or {}
            if gates.get("bound_task_id") != task_id and task_id not in (gates.get("spent") or {}):
                continue
            bound = True
            for worker in workers.values():
                if worker.get("task_id") == candidate.get("id") and worker.get("status") == "running":
                    return dict(worker), "gate"
        if bound:
            return None, "gate"
        fallback = self.foreman_for(project_id or "", data=data)
        return fallback, ("project" if fallback is not None else "none")

    def root_takes_driverless_locked(self, data: dict[str, Any], task: dict[str, Any]) -> None:
        """The root continuing or launching work nobody drives is the root driving it.

        `driven_by` was stamped only at creation and on a root `worker stop`,
        so a task whose lead ended any other way kept naming that dead lead,
        and the root's own continue-and-launch appointed an idle lead beside
        it -- as did every watchdog pass. Call inside the state lock.
        """
        if task.get("role") != "worker" or self.caller_role() != "root":
            return
        if self.driver_resolution(task["id"], data=data)[0] is None:
            task["driven_by"] = "root"
            task["adopted_by"] = None

    def hand_lead_work_to_root(self, lead_worker_id: str) -> list[str]:
        """Record that the root now drives what this lead was driving.

        Standing a lead down is how the root takes a unit of work over, and
        the record has to say so: otherwise every task the lead was driving
        resolves to no driver the moment it stops, the watchdog reads them
        as orphaned, and appoints another lead -- which the root stops, and
        round again. Returns the ids of the tasks handed over.
        """
        with self.store.locked() as data:
            return self._hand_lead_work_to_root_locked(data, lead_worker_id)

    def _hand_lead_work_to_root_locked(self, data: dict[str, Any], lead_worker_id: str) -> list[str]:
        handed: list[str] = []
        lead = data.get("workers", {}).get(lead_worker_id) or {}
        lead_task_id = str(lead.get("task_id") or "")
        lead_task = data.get("tasks", {}).get(lead_task_id) or {}
        if lead_task.get("role") != "foreman":
            return handed
        gates = lead_task.get("gates") or {}
        bound = {gates.get("bound_task_id")} | set((gates.get("spent") or {}).keys())
        for task in data.get("tasks", {}).values():
            if task.get("role") == "foreman" or task.get("project_id") != lead_task.get("project_id"):
                continue
            # Delivered or discarded work needs no driver. Everything
            # else does, an open PR and a held approval included: those
            # are what the PR waker and the release act on next.
            if task.get("status") in _DELIVERED_OR_DROPPED:
                continue
            adopter = str(task.get("adopted_by") or "")
            # The adopter is this lead when it is any session of this
            # lead's TASK: a continued lead keeps its id on the record
            # while its session id changes, and judging by session alone
            # read a replacement session's adopted work as somebody else's.
            adopter_task = str((data.get("workers", {}).get(adopter) or {}).get("task_id") or "")
            same_lead = bool(adopter) and (adopter == lead_worker_id or adopter_task == lead_task_id)
            # Adoption by another lead outranks this lead's history, as
            # it does in `driver_resolution`; that work stays that lead's.
            if adopter and not same_lead:
                continue
            mine = (
                same_lead
                or task.get("created_by") == lead_worker_id
                or task.get("created_by_task") == lead_task_id
                or task.get("id") in bound
            )
            if not mine:
                continue
            task["driven_by"] = "root"
            task["adopted_by"] = None
            handed.append(task["id"])
        return handed

    def hand_root_work_to_lead(
        self, lead_worker_id: str, *, ticket: str | None = None, task_ids: list[str] | None = None
    ) -> list[str]:
        """Record that a lead now drives root-driven work: `helm lead` and
        `helm route` are the deliberate hand-off, and the record must say so
        or every report and PR event keeps resolving to the root. Named work
        only -- by ticket, or by task id -- never the whole project. Returns
        the ids handed over.
        """
        wanted = (ticket or "").strip().lower()
        chosen = set(task_ids or [])
        if not wanted and not chosen:
            return []
        handed: list[str] = []
        with self.store.locked() as data:
            lead = data.get("workers", {}).get(lead_worker_id) or {}
            lead_task = data.get("tasks", {}).get(str(lead.get("task_id") or "")) or {}
            if lead_task.get("role") != "foreman":
                return handed
            for task in data.get("tasks", {}).values():
                if task.get("role") == "foreman" or task.get("project_id") != lead_task.get("project_id"):
                    continue
                if task.get("driven_by") != "root" or task.get("status") in _DELIVERED_OR_DROPPED:
                    continue
                if task.get("id") not in chosen and (ticket_of(task) or "").lower() != wanted:
                    continue
                task["adopted_by"] = lead_worker_id
                handed.append(task["id"])
        return handed

    @staticmethod
    def _live_session_of(
        data: dict[str, Any], worker: dict[str, Any], task_id: Any
    ) -> dict[str, Any] | None:
        """The live session of the task `worker` ran, or None.

        That worker while it still runs; otherwise whichever session that same
        task runs in now -- the replacement a continued task was given. Never
        another task's session: a lead whose task has no live session has no
        stand-in.
        """
        if worker.get("status") == "running" and (not task_id or worker.get("task_id") == task_id):
            return dict(worker)
        if not task_id:
            return None
        live = [
            other for other in data.get("workers", {}).values()
            if other.get("task_id") == task_id and other.get("status") == "running"
        ]
        if not live:
            return None
        return dict(max(live, key=lambda other: str(other.get("started_at") or other.get("created_at") or "")))

    def driver_named(
        self, project_id: str, name: str, *, data: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """The project's live driver called `name`, if it has one.

        A name is how a follow-up finds the work it is about. Without this the
        only two things a request could do were queue behind whatever driver
        answered first, or start a new one -- so "still blocked on the same
        thing" either waited behind unrelated work or spawned an agent that
        had never heard of it.

        Compared case-insensitively because a tracker id is typed by hand and
        a driver named from prose is lowercase; the name is a way to address
        something, not a key.
        """
        wanted = (name or "").strip().lower()
        if not wanted:
            return None
        data = data if data is not None else self.store.load()
        for worker in data.get("workers", {}).values():
            if worker.get("project_id") != project_id or worker.get("status") != "running":
                continue
            task = data.get("tasks", {}).get(worker.get("task_id")) or {}
            if task.get("role") != "foreman":
                continue
            if task_name(task).lower() == wanted:
                return dict(worker)
        return None

    @staticmethod
    def _lead_inherits_ticket(data: dict[str, Any], task: dict[str, Any]) -> list[str]:
        """Name an unnamed lead after the ticketed task it just took on. Call under lock.

        A lead appointed with no ticket -- by `helm run`, a launch, a heal, or
        a request that named none -- is called by its task id, and its tab
        reads `lead t-...`. The moment it creates a worker task for a ticket,
        or spends its gate pair on one, it is doing that ticket's work, and
        that is what a human calls it. It also makes the next `route --ticket`
        for that work find this lead rather than appoint a second one.

        Only a lead with no ticket of its own: a lead already named for one
        unit of work is not renamed by the next task it creates. Returns the
        task ids of the leads that took the name.
        """
        if task.get("role") != "worker":
            return []
        ticket = ticket_of(task)
        if not ticket:
            return []
        tasks = data.get("tasks", {})
        candidates = []
        creator = data.get("workers", {}).get(str(task.get("created_by") or "")) or {}
        creator_task_id = task.get("created_by_task") or creator.get("task_id")
        if creator_task_id:
            candidates.append(tasks.get(creator_task_id))
        candidates.extend(
            candidate for candidate in tasks.values()
            if (candidate.get("gates") or {}).get("bound_task_id") == task["id"]
        )
        named: list[str] = []
        for lead in candidates:
            if not lead or lead.get("role") != "foreman" or lead.get("ticket"):
                continue
            if lead.get("project_id") != task.get("project_id"):
                continue
            lead["ticket"] = ticket
            named.append(lead["id"])
        return named

    @staticmethod
    def _live_foreman_task_in(data: dict[str, Any], project_id: str) -> dict[str, Any] | None:
        """The task record of the project's running foreman, from state in hand.

        Gates live on the foreman's own driving task, not on the worker task
        they eventually clear -- one foreman drives one requirement/solution
        cycle at a time, and a worker task only ever consumes that decision.
        """
        for worker in data.get("workers", {}).values():
            if worker.get("project_id") != project_id or worker.get("status") != "running":
                continue
            task = data.get("tasks", {}).get(worker.get("task_id"))
            if (task or {}).get("role") == "foreman":
                return task
        return None

    @staticmethod
    def _live_foreman_in(data: dict[str, Any], project_id: str) -> dict[str, Any] | None:
        """The project's running foreman, read from state already in hand.

        `foreman_for` re-reads the store, which is wrong for a caller that is
        holding the lock: it would answer from the copy on disk rather than the
        one about to be written.
        """
        for worker in data.get("workers", {}).values():
            if worker.get("project_id") != project_id or worker.get("status") != "running":
                continue
            task = data.get("tasks", {}).get(worker.get("task_id"))
            if (task or {}).get("role") == "foreman":
                return worker
        return None

    @staticmethod
    def _superseded_foreman_report(
        data: dict[str, Any], entry: dict[str, Any]
    ) -> bool:
        """True when this report came from a foreman that has been replaced.

        A foreman that escalates ends `blocked`, and that record is permanent
        evidence of what happened -- rightly. But appointing its replacement
        IS the answer to the escalation, so continuing to present it as
        needing the commander turns the attention list into a list of things
        already dealt with. Seven such entries on one project trained the
        reader to skim past the two that were real.
        """
        task_id = entry.get("task_id")
        if not task_id:
            return False
        task = data.get("tasks", {}).get(task_id)
        if not task or task.get("role") != "foreman":
            return False
        if task.get("status") not in {"blocked", "failed"}:
            return False
        # WHAT ANSWERS THE ESCALATION IS THAT A REPLACEMENT WAS APPOINTED --
        # not that it is still running. The first version of this required a
        # LIVE successor, which held only while one happened to be driving:
        # a foreman that took over, finished the work and stood down left every
        # blocker behind it summoning a human again. Six such entries, aged 7
        # to 18 hours, were still on the attention list the morning after the
        # work they described had been completed and merged.
        #
        # So: a successor in ANY state supersedes. Live is one case; created
        # later is the other, and `created_at` decides it. The tie that
        # timestamps cannot resolve -- two foremen appointed in the same second
        # -- is why the live test is kept rather than replaced.
        # SUCCESSION IS ORDERED BY `created_at`, and the mapping's own order
        # cannot substitute for it: state is written with `sort_keys=True`, so
        # `data["tasks"]` comes back in ALPHABETICAL ID ORDER. Task ids are
        # random hex, which makes that ordering random -- an insertion-order
        # reading of it looked right and failed intermittently.
        #
        # `created_at` has one-second resolution, so two foremen appointed in
        # the same second tie and neither reads as later. That is why the LIVE
        # test below is kept as well as the timestamp: in the tie that matters
        # -- a replacement appointed moments after the escalation -- the
        # replacement is still running.
        # A SUCCESSOR IS ON THE SAME WORK, not merely in the same project.
        # This matched any other lead task in the project, which was the same
        # thing only while a project had one lead at a time. With several, an
        # unrelated lead running unit B silently answered unit A's escalation:
        # lead A blocked and unanswered, lead B busy elsewhere, and A's blocker
        # vanished from the attention list because B existed. Reproduced by an
        # independent review.
        #
        # The name is what identifies the work -- a lead is appointed for a
        # ticket or a request and named after it -- so a successor must carry
        # the same name. A lead with no name supersedes nothing and is
        # superseded by nothing, which errs toward SHOWING an escalation.
        # That is the right direction to err: hiding a real blocker costs more
        # than one line of noise, and over-suppression is the defect here.
        # Derived WITHOUT the id fallback that `task_name` supplies. The guard
        # below reads "no name supersedes nothing", and an id satisfies it only
        # by accident -- every task has a unique one, so `mine` was never empty
        # and the comparison could never match anything either. Two leads that
        # genuinely share a unit of work then failed to recognise each other.
        mine = ticket_of(task) or title_of(task)
        created_at = task.get("created_at") or ""
        for other in data.get("tasks", {}).values():
            if other.get("role") != "foreman":
                continue
            if other.get("project_id") != task.get("project_id"):
                continue
            if other.get("id") == task_id:
                continue
            if not mine or task_name(other, fallback="") != mine:
                continue
            if other.get("status") in {"created", "allocated", "running"}:
                return True
            # A successor that took over and has SINCE FINISHED answers the
            # escalation just as well as one still running. Requiring a live
            # replacement was the original defect: every blocker behind a
            # foreman that did the work and stood down started summoning again.
            if (other.get("created_at") or "") > created_at:
                return True
        return False

    def pending_foreman_requests(
        self, project_id: str, *, data: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Requests routed to this project's task lead that it has not acted on.

        ``helm route`` records the commander's request as an ``answer`` on the
        foreman's own task, then relies on the foreman reading it when it comes
        up. That read had nowhere to happen: the record a foreman is told to
        re-read is built from tasks, situation, action items and evidence, and
        never looked at its own inbound messages. A foreman appointed by the
        same ``route`` call was the case that always lost -- its brief is
        composed while it is being appointed, which is strictly before the
        request is recorded, so the request could appear in neither. It came
        up, correctly saw nothing in flight, and stood down while the commander
        had been told the request was safely recorded.

        Pending is derived rather than marked, for the same reason the rest of
        this record is: a ``seen`` flag would be written by whoever happened to
        read the status, and the root reads it far more often than the foreman
        does. A request counts as acted on once the foreman itself has spoken
        after it arrived -- any push of its own is evidence it read the record
        that carried the request. Nothing is stored, so this cannot drift.
        """
        data = data if data is not None else self.store.load()
        messages = data.get("messages", [])
        # ONE ANSWERED-UP-TO POSITION PER DRIVER, not one per project. A
        # project can now run several drivers, and "has it replied since?" is
        # a question about the driver the request was addressed to. Computed
        # once for the project, a busy driver's reply marked every other
        # driver's unread request as acted on: the request was recorded,
        # reported as recorded, and then never shown to anybody again.
        #
        # Only a LIVE driver can still act on one. A stood-down driver's
        # unread request is not pending on anybody -- it is lost, and it
        # surfaces to the commander as an undriven project instead.
        #
        # Ordered by position, not by `created_at`. Timestamps here are
        # second-resolution, and a driver answering promptly lands its reply
        # inside the same second as the request -- which read as "already
        # replied" and hid the request, reintroducing the bug this exists to
        # close. Append order is the actual sequence and has no ties.
        replied_at: dict[str, int] = {}
        for worker in data.get("workers", {}).values():
            if worker.get("project_id") != project_id or worker.get("status") != "running":
                continue
            task = data.get("tasks", {}).get(worker.get("task_id")) or {}
            if task.get("role") != "foreman":
                continue
            replied_at[str(task.get("id"))] = max(
                (
                    index
                    for index, message in enumerate(messages)
                    if message.get("worker_id") == worker["id"]
                    and message.get("kind") != self.ANSWER_MESSAGE_KIND
                ),
                default=-1,
            )
        if not replied_at:
            return []
        return [
            {
                "message_id": message["id"],
                "task_id": message.get("task_id"),
                "at": message.get("created_at"),
                "text": message.get("text", ""),
            }
            for index, message in enumerate(messages)
            if message.get("kind") == self.ANSWER_MESSAGE_KIND
            and index > replied_at.get(str(message.get("task_id")), index)
            # An `answer` is how `route` records a commander's request, and it
            # is also how several internal paths record a notice -- cleanup
            # writes one per worker to say an escalation is settled. Those are
            # statements, not questions: nobody is waiting on the foreman to
            # act on them, and counting them told the commander a foreman was
            # ignoring instructions it had never been given. A single sweep of
            # this root produced 3,980 of them. The writers already mark
            # themselves in the payload, so this only had to start reading it.
            and not (message.get("payload") or {}).get("source")
        ]

    def foreman_brief(self, project_id: str, *, request: str | None = None) -> str:
        """The role document a project's task lead is started with.

        A foreman is a bounded delegate, not a second coordinator: it drives
        loops inside one project so Helm is not the thing running them, while
        every protected action and the approval gate stay at the root.
        """
        data = self.store.load()
        project = self._project(data, project_id)
        status = self.project_status(project_id)
        # `helm` is not on an agent's PATH, so every bare `helm ...` the rules
        # name failed with "command not found" until the lead guessed the
        # invocation. Said first, so no cut can take it.
        invocation = (
            "`helm` in everything below means this exact command; it is not on "
            f"your PATH, so run it as:\n  {shlex.join(self._helm_command())} <arguments>"
        )
        lines = [
            invocation,
            "",
            FOREMAN_RULES,
            "",
            f"PROJECT: {project.get('name')} ({project_id})",
        ]
        # A foreman appointed *by* a `route` call is the case that always lost
        # the request: its brief is composed here, during appointment, which is
        # strictly before `route` can record the request against a worker that
        # does not exist yet. So the request is passed in and written into the
        # document directly. Nothing derived, nothing to read later, nothing to
        # race: the agent cannot come up without it in front of it.
        pending = list(status["pending_requests"])
        if request and (request or "").strip():
            pending.insert(0, {"at": now(), "text": request})
        if pending:
            # First, and before the state of play, because it is the only part
            # of this document that is someone waiting on an answer. A foreman
            # whose brief opened with a quiet project read "nothing to drive"
            # and stood down on top of an unread request.
            lines.append("")
            lines.append(
                "REQUESTS ROUTED TO YOU -- ACT ON THESE. The commander sent "
                "these to this project and is waiting; they are not a summary "
                "of past work. Do not stand down while one is unanswered:"
            )
            block = "\n".join(f"- [{entry['at'][:10]}] {entry['text']}" for entry in pending)
            # The role document comes first, so a long request is what the
            # brief limit cut. Kept whole in a file instead, and pointed at.
            room = SAFE_TEXT_LIMIT - len(invocation) - len(FOREMAN_RULES) - self._FOREMAN_STATE_RESERVE
            if len(block) > room:
                digest = hashlib.sha256(block.encode("utf-8")).hexdigest()[:12]
                spill = self.store.directory / "briefs" / f"requests-{project_id}-{digest}.md"
                if spill_text(spill, block):
                    block = block[: room - 300].rstrip() + (
                        "\n[...the routed requests run past what this brief can hold. "
                        f"READ ALL OF THEM at\n  {spill}\nbefore you act.]"
                    )
            lines.append(block)
        # Ahead of the state of play for the same reason as the requests: a
        # stalled worker is something to act on, the history is not.
        # Every list below grows with the project's age, so each shows its
        # newest few and says how many more the full status holds.
        more = f"helm project status {project_id} --all"
        if status["needs_attention"]:
            lines.append("")
            lines.append("NEEDS ATTENTION NOW:")
            shown, hidden = newest(status["needs_attention"])
            for entry in shown:
                lines.append(
                    f"- {entry['worker_id']} [{entry['verdict']}] {str(entry['detail'])[:200]}"
                )
            if hidden:
                lines.append(f"- and {hidden} more: {more}")
        lines.extend([
            "",
            "CURRENT STATE OF PLAY (re-read it with `helm project status "
            f"{project_id}` rather than trusting this snapshot):",
        ])
        shown, hidden = newest(status["situation"])
        if hidden:
            lines.append(f"- {hidden} earlier: {more}")
        for entry in shown:
            lines.append(f"- {entry['at'][:10]} {entry['text']}")
        if status["unmerged"]:
            lines.append("")
            lines.append("UNMERGED WORK, newest first (you may drive it; only the human merges):")
            shown, hidden = newest(status["unmerged"])
            for entry in reversed(shown):
                name = task_name(data["tasks"].get(entry["task_id"]), fallback=entry["task_id"])
                lines.append(f"- {entry['task_id']} [{entry['status']}] {name}")
            if hidden:
                lines.append(f"- and {hidden} more: {more}")
        return "\n".join(lines)

    #: Room left in a lead's brief for the state of play after its rules and requests.
    _FOREMAN_STATE_RESERVE = 3000

    def create_foreman_task(
        self,
        project_id: str,
        *,
        agent: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        request: str | None = None,
        ticket: str | None = None,
    ) -> dict[str, Any]:
        """Create the task a project's task lead runs as.

        It gets one domain, and it is about driving rather than about the work
        it drives: how to brief a worker, when to answer instead of escalate,
        and what a review is worth. The work itself gets its own domain
        resolved per task, so the foreman's domain must not be the work's --
        a driver carrying `software-delivery` would leak it into every task it
        creates, including the ones that are not code.

        THE NAME COMES FROM THE REQUEST, not from the brief. Every other task
        can be named from its own brief because a brief opens by saying what
        the work is; a driver's brief is its role document, which opens by
        saying what a driver is. Named from that, every driver in every
        project came out `project-s-foreman` -- identical, so the commander
        reading a list of them got `project-s-foreman-2` and `-3` and had to
        resolve each line anyway. The request is the only thing at appointment
        that says which unit of work this driver is for, so it is what the
        name is taken from: its tracker id if it carries one, a few words of
        it otherwise.
        """
        brief = self.foreman_brief(project_id, request=request)
        ticket = ticket or ticket_of({"brief": request or ""}) or None
        return self.create_task(
            project_id,
            brief,
            agent=agent,
            model=model,
            effort=effort,
            domain=FOREMAN_DOMAIN,
            role="foreman",
            ticket=ticket,
            title=None if ticket else request,
        )

    def project_wants_foreman(self, project_id: str) -> bool:
        """Whether this project runs with a foreman. Default: yes.

        Every project that gets work gets a driver, because the alternative is
        the coordinator remembering to appoint one at the right moment -- and
        a rule that depends on remembering is exactly the failure this exists
        to remove.

        A project that genuinely does not want one says `"foreman": false` in
        its own `.helm/project.json`. That is the whole of what a project may
        say on the subject: it asks for a driver or declines one, and never
        says what the driver may do, because authority is Helm's and a project
        file is untrusted guidance.
        """
        data = self.store.load()
        project = self._project(data, project_id)
        if isinstance(project.get("foreman"), bool):
            return project["foreman"]
        root = canonical(project["root"])
        if not (root / ".helm" / "project.json").exists():
            return True
        with contextlib.suppress(HelmError, SafetyError, OSError):
            return bool(self._discovery_settings(root).get("foreman", True))
        return True

    def foreman_for(
        self, project_id: str, *, data: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """The live foreman for a project, if it already has one.

        One project, one foreman. Two drivers answering the same worker is
        worse than none: the worker gets contradictory instructions and each
        foreman thinks the other's answer was its own.

        Takes an optional snapshot for the same reason its caller above does:
        asked once per project inside a loop, its own `load` was re-parsing
        the whole document per project to answer a question the caller had
        already read the state to ask.
        """
        data = data if data is not None else self.store.load()
        for worker in data.get("workers", {}).values():
            if worker.get("project_id") != project_id or worker.get("status") != "running":
                continue
            task = data.get("tasks", {}).get(worker.get("task_id"))
            if (task or {}).get("role") == "foreman":
                return dict(worker)
        return None

    def lead_awaits_commander(self, data: dict[str, Any], lead_task: dict[str, Any]) -> str:
        """What this lead is waiting on the commander for, or "" when nothing.

        A proposed gate not yet decided, or a question or blocker of its own
        nobody has answered: the lead is correctly idle on a human.
        """
        gates = lead_task.get("gates") or {}
        for kind in ("requirement", "solution"):
            gate = gates.get(kind)
            if gate and gate.get("confirmed_at") is None and not gate.get("skipped"):
                return f"its {kind} gate is waiting on your decision"
        sessions = {
            worker_id for worker_id, worker in data.get("workers", {}).items()
            if worker.get("task_id") == lead_task.get("id")
        }
        asked_at = answered_at = -1
        for index, message in enumerate(data.get("messages", [])):
            if message.get("worker_id") not in sessions:
                continue
            if message.get("kind") in {"question", "blocker"}:
                asked_at = index
            # Only an answer written to answer it: a routed request, a PR
            # event or an approval release is also an `answer` to the lead,
            # and arriving later it marked an older escalation answered.
            elif message.get("kind") == self.ANSWER_MESSAGE_KIND and self._answer_is_a_drivers(message):
                answered_at = index
        if asked_at > answered_at:
            return "its escalation is unanswered"
        return ""

    def lead_holds_work(self, data: dict[str, Any], lead_task: dict[str, Any]) -> str:
        """Why this lead must not stand down yet, or "" when it is truly idle.

        What it awaits from the commander, a decided gate pair it has not
        spent on a task yet, or a request routed to it it has not answered.
        The last two are the lead's own to act on, so they hold it only for
        LEAD_HOLD_MAX_AGE_SECONDS: past that the lead is stalled on them,
        which health still shows, and keeping it alive forever helps nobody.
        """
        waiting = self.lead_awaits_commander(data, lead_task)
        if waiting:
            return waiting
        gates = lead_task.get("gates") or {}
        decided = all(gates.get(kind) for kind in ("requirement", "solution"))
        if decided and gates.get("bound_task_id") is None:
            touched = max(
                str(gates[kind].get(stamp) or "")
                for kind in ("requirement", "solution")
                for stamp in ("proposed_at", "confirmed_at")
            )
            if self._recent(touched):
                return "its confirmed gates are not spent on a task yet"
        pending = self.pending_foreman_requests(str(lead_task.get("project_id") or ""), data=data)
        if any(
            entry.get("task_id") == lead_task.get("id") and self._recent(entry.get("at"))
            for entry in pending
        ):
            return "a request routed to it is unanswered"
        return ""

    LEAD_HOLD_MAX_AGE_SECONDS = 24 * 60 * 60

    @classmethod
    def _recent(cls, stamp: Any) -> bool:
        try:
            age = (_dt_now() - _parse_iso(stamp)).total_seconds()
        except (TypeError, ValueError):
            return False
        return age < cls.LEAD_HOLD_MAX_AGE_SECONDS

    def stand_down_idle_foreman(self, project_id: str) -> dict[str, Any] | None:
        """Let a project's task lead finish once there is nothing left to drive.

        A foreman was appointed once and never terminated, while releasing a
        project's space requires that no worker in the project is running. So
        for any project with a task lead -- which is every project by default --
        "a finished project releases its space" could never happen. A guarantee
        that cannot fire is worse than no guarantee: it reads as automatic
        cleanup while spaces accumulate for every project ever touched.

        Standing down is safe precisely because a foreman is not supposed to
        carry anything: re-appointment is automatic on the next command that
        starts work, and a fresh foreman is designed to take a project over
        from its status record rather than from a conversation it can no longer
        read. An approval-needed task is deliberately not a reason to stay --
        it is waiting on a human, not on a driver.
        """
        data = self.store.load()
        foreman_tasks = {
            task["id"]
            for task in data.get("tasks", {}).values()
            if task.get("project_id") == project_id and task.get("role") == "foreman"
        }
        if not foreman_tasks:
            return None
        for task in data.get("tasks", {}).values():
            if task.get("project_id") != project_id or task["id"] in foreman_tasks:
                continue
            if task.get("status") in self._DRIVEN_TASK_STATES:
                return None
        leads = []
        for worker in data.get("workers", {}).values():
            if worker.get("project_id") != project_id or worker.get("status") != "running":
                continue
            if worker.get("task_id") in foreman_tasks:
                leads.append(worker)
            else:
                # Something it is driving is still alive; it is not idle.
                return None
        # Oldest first, and never one the commander still owes an answer: a
        # lead stood down on top of an open gate or an unread request left
        # the decision with nobody to act on it.
        leads.sort(key=lambda worker: (str(worker.get("started_at") or ""), worker["id"]))
        candidate = next(
            (
                worker for worker in leads
                if not self.lead_holds_work(data, data["tasks"][worker["task_id"]])
            ),
            None,
        )
        if candidate is None:
            return None
        self._terminate_process(candidate.get("pid"))
        with self.store.locked() as locked:
            worker = locked["workers"][candidate["id"]]
            task = self._task(locked, worker["task_id"])
            project = self._project(locked, project_id)
            worker["status"] = "completed"
            worker["exit_code"] = 0
            worker["ended_at"] = now()
            if task["status"] not in _TERMINAL_WORKER_TASK_STATES:
                task["status"] = "completed"
            self._message(
                locked, project, task, worker, "status",
                "Task lead stood down: nothing left to drive",
                {"status": "completed"},
            )
            # "Nothing left to drive" is not the same as "nothing left to
            # decide": a completed task is not a driven state, so a project
            # whose work finished and was never merged stands its foreman down
            # and would otherwise leave that branch with nobody responsible
            # for it at all.
            with contextlib.suppress(HelmError, OSError):
                self.raise_delivery_decision_for_project(
                    project_id, data=locked, source="Task lead stood down"
                )
            # The work it drove is the root's now, as on a root `worker
            # stop`; left naming the ended lead, it read as orphaned and got
            # a new lead. In this lock, so no reader sees the lead ended and
            # its work still naming it.
            self._hand_lead_work_to_root_locked(locked, worker["id"])
            return dict(worker)
