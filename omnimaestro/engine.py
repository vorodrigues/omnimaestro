"""Deterministic engine, Specification and Planning: Plan creation, Approve/Regenerate/Reject, chat and agent questions.

Cards are addressed as "SPEC", "PLAN" or "CARD-<kk>". Every write goes through the vault layer and every
state change is published on the EventBus (kinds: plan_created, spec_approved, planning_started,
plan_approved, regenerated, plan_rejected, question_asked, question_answered, question_resolved).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

from omnimaestro import agents
from omnimaestro.agent_context import planner_message, specifier_message
from omnimaestro.agents import OmnigentSetup
from omnimaestro.events import Event, EventBus
from omnimaestro.mcp_server import Owner
from omnimaestro.notifications import Notifier
from omnimaestro.omnigent_client import OmnigentAPIError, OmnigentClient
from omnimaestro.projects import Project
from omnimaestro.registry import Registry
from omnimaestro.vault import _LOCK as VAULT_LOCK
from omnimaestro.vault import Document, PlanVault, allocate_plan_number, slugify
from omnimaestro.watcher import SessionWatcher

log = logging.getLogger(__name__)

SPEC, PLAN = "SPEC", "PLAN"
ACTIONS = ("accept", "decline", "cancel")


class EngineError(Exception):
    """Action refused by the engine rules; nothing was changed."""


def _label(owner: Owner) -> str:
    return {"specifier": SPEC, "planner": PLAN}.get(owner.role, owner.card)


def _questions(params: dict) -> list[dict]:
    """AskUserQuestion questions; empty for other elicitations (tool approvals: Allow = accept, Deny = decline)."""
    return (params.get("ask_user_question") or {}).get("questions") or []


def _answered(value) -> bool:
    values = value if isinstance(value, list) else [value]
    return bool(values) and all(isinstance(v, str) and v.strip() for v in values)


def _require_review(kind: str, document: Document | None) -> Document:
    if document is None or document.status != "under_review":
        status = document.status if document else "not written yet"
        raise EngineError(f"The {kind} is {status}; Approve and Regenerate apply only to a {kind} under review")
    return document


def _question(vault: PlanVault, card: str) -> dict | None:
    if card == SPEC:
        return vault.read_spec().question
    if card == PLAN:
        return getattr(vault.read_plan(), "question", None)
    return vault.read_card(card).question


def _set_question(vault: PlanVault, card: str, question: dict | None) -> None:
    if card == SPEC:
        vault.write_spec(question=question)
    elif card == PLAN:
        vault.write_plan(question=question)
    else:

        def mutate(target) -> None:
            target.question = question
            if question is not None:
                target.attention = "question"
            elif target.attention == "question":
                target.attention = "none"

        vault.update_card(card, mutate)


class Engine:
    def __init__(
        self,
        registry: Registry,
        events: EventBus,
        notifier: Notifier,
        client: OmnigentClient,
        setup: OmnigentSetup,
        owners: Callable[[str], list[Owner]],
        *,
        reconnect_delay: float = 1.0,
    ):
        self.registry = registry
        self.events = events
        self.notifier = notifier
        self.client = client
        self.setup = setup
        self.owners = owners
        self.watcher = SessionWatcher(client, on_elicitation=self._on_elicitation, on_resolved=self._on_resolved, reconnect_delay=reconnect_delay)

    async def start(self) -> None:
        """Watch the live session of every Plan in Specification or Planning (Phase 8 adds the card sessions)."""
        for plan in self.registry.index.plans():
            session = {"specification": plan["spec_session_id"], "planning": plan["plan_session_id"]}.get(plan["stage"])
            if session:
                self.watcher.watch(session)

    async def close(self) -> None:
        await self.watcher.close()

    # --- Helpers ----------------------------------------------------------------

    def _project(self, name: str) -> Project:
        if name not in self.registry.projects:
            raise EngineError(f"Unknown Project {name!r}")
        return self.registry.projects[name]

    def _publish(self, kind: str, project: str, plan: int, card: str | None, session: str | None = None, **data) -> None:
        self.events.publish(Event(kind, project, plan, card, session, data))

    async def _start_session(self, project: str, agent: str, workspace: Path, title: str) -> str:
        """The single place where agent sessions are created (Phase 8 applies the global concurrency limit here)."""
        if project not in self.setup.project_ids:
            self.setup.project_ids[project] = await self.client.ensure_project(project)
        session = await self.client.create_session(
            agent_id=self.setup.agent_ids[agent], project_id=self.setup.project_ids[project], host_id=self.setup.host_id, workspace=workspace, title=title,
        )
        return session["id"]

    # --- Plan creation and Planning ---------------------------------------------

    async def create_plan(self, project: str, title: str, description: str) -> PlanVault:
        """Branch + Plan worktree, SPEC card (`under_development`) and a specifier session started with the description."""
        title, description = title.strip(), description.strip()
        if not title or not description:
            raise EngineError("A Plan needs a title and an initial description")
        target = self._project(project)
        git = self.registry.gits[project]

        def prepare() -> tuple[PlanVault, Path]:
            number = allocate_plan_number(target.path)
            worktree = git.create_plan_worktree(number)
            vault = PlanVault.at(worktree if self.registry.versioning else target.path, number, slugify(title), project, self.registry.index)
            vault.create(title=title)
            return vault, worktree

        vault, worktree = await asyncio.to_thread(prepare)
        session = await self._start_session(project, agents.SPECIFIER, worktree, f"{project} {vault.id} SPEC: {title}")
        # Written before the first message: the agent's MCP calls are authorized from the files.
        await asyncio.to_thread(vault.write_spec, session_id=session)
        self.watcher.watch(session)
        await self.client.send_message(session, specifier_message(target, vault, worktree, title, description))
        self._publish("plan_created", project, vault.number, SPEC, session, title=title)
        return vault

    async def _start_planning(self, project: str, vault: PlanVault, title: str) -> str:
        worktree = self.registry.gits[project].plan_worktree(vault.number)
        session = await self._start_session(project, agents.PLANNER, worktree, f"{project} {vault.id} PLAN: {title}")
        await asyncio.to_thread(vault.write_plan, session_id=session)  # PLAN.md `under_development`, owned by the planner
        self.watcher.watch(session)
        await self.client.send_message(session, planner_message(self._project(project), vault, worktree))
        self._publish("planning_started", project, vault.number, PLAN, session)
        return session

    # --- Approve / Regenerate / Reject ------------------------------------------

    async def approve(self, project: str, number: int, card: str, edits: str | None = None) -> None:
        """Save the edits (empty = none), freeze the document, commit it and advance: SPEC -> Planning, PLAN -> cards in Backlog.

        Raises EngineError, VaultError, or PlanValidationError for edits that break the PLAN structure.
        """
        if card not in (SPEC, PLAN):
            raise EngineError(f"Approve applies to SPEC or PLAN, not {card}")
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        edits = edits if edits and edits.strip() else None
        git = self.registry.gits[project]

        def freeze() -> tuple[Document, list[str]]:
            with VAULT_LOCK:
                if card == SPEC:
                    document = _require_review(SPEC, vault.read_spec())
                    vault.write_spec(body=edits, status="approved", question=None)
                    cards = []
                else:
                    document = _require_review(PLAN, vault.read_plan())
                    vault.write_plan(body=edits, status="approved", question=None)
                    cards = [c.id for c in vault.create_cards()]
            git.commit_vault(vault, "spec_approved" if card == SPEC else "plan_approved")
            return document, cards

        document, cards = await asyncio.to_thread(freeze)
        self.watcher.unwatch(document.session_id)
        if card == SPEC:
            self._publish("spec_approved", project, number, SPEC, document.session_id)
            await self._start_planning(project, vault, document.title or vault.slug)
        else:
            self._publish("plan_approved", project, number, PLAN, document.session_id, cards=cards)

    async def regenerate(self, project: str, number: int, card: str, instructions: str, edits: str | None = None) -> None:
        """Save the edits, send exactly `instructions` to the responsible session and set the status back to `under_development`."""
        if card not in (SPEC, PLAN):
            raise EngineError(f"Regenerate applies to SPEC or PLAN, not {card}")
        if not instructions or not instructions.strip():
            raise EngineError("Regenerate needs instructions for the agent; nothing was sent")
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        edits = edits if edits and edits.strip() else None

        def reopen() -> str:
            with VAULT_LOCK:
                if card == SPEC:
                    document = _require_review(SPEC, vault.read_spec())
                    vault.write_spec(body=edits, status="under_development")
                else:
                    document = _require_review(PLAN, vault.read_plan())
                    vault.write_plan(body=edits, status="under_development")
            return document.session_id

        session = await asyncio.to_thread(reopen)
        await self.client.send_message(session, instructions)
        self._publish("regenerated", project, number, card, session)

    async def reject(self, project: str, number: int) -> None:
        """Archive every Omnigent session of the Plan, then delete its worktrees, branches, folder and index entry."""
        self._project(project)
        vault = self.registry.plan_vault(project, number)

        def sessions() -> list[str]:
            spec, plan = vault.read_spec(), vault.read_plan()
            ids = [spec.session_id, plan and plan.session_id]
            for card in vault.list_cards():
                ids += [card.generator_session_id, *card.evaluator_session_ids]
            return list(dict.fromkeys(filter(None, ids)))

        ids = await asyncio.to_thread(sessions)
        for session in ids:
            try:
                await self.client.archive_session(session)
            except OmnigentAPIError as error:
                if error.status != 404:  # an already deleted session is fine; anything else keeps the Plan for a retry
                    raise
        for session in ids:
            self.watcher.unwatch(session)
        await asyncio.to_thread(self.registry.gits[project].reject_plan, vault)
        self._publish("plan_rejected", project, number, None, sessions=ids)

    # --- Chat -------------------------------------------------------------------

    async def chat(self, project: str, number: int, card: str, text: str) -> str:
        """Forward a chat message to the card's current session; returns that session id."""
        if not text.strip():
            raise EngineError("Empty chat message")
        self._project(project)
        vault = self.registry.plan_vault(project, number)

        def current() -> str | None:
            if card == SPEC:
                return vault.read_spec().session_id
            if card == PLAN:
                return getattr(vault.read_plan(), "session_id", None)
            target = vault.read_card(card)
            return target.evaluator_session_ids[-1] if target.column == "reviewing" and target.evaluator_session_ids else target.generator_session_id

        session = await asyncio.to_thread(current)
        if session is None:
            raise EngineError(f"{card} has no agent session yet")
        await self.client.send_message(session, text)
        return session

    # --- Agent questions (Omnigent elicitations) --------------------------------

    async def answer(self, project: str, number: int, card: str, content: dict | None = None, *, action: str = "accept") -> bool:
        """Deliver the user's answer to the pending question of `card` and clear its attention.

        AskUserQuestion: `content` maps every question text to a label or free text (a list when multiSelect).
        Other elicitations (tool approvals): `action` accept (Allow) or decline (Deny), no content.
        Returns False when Omnigent no longer had the elicitation (answered elsewhere or expired).
        """
        if action not in ACTIONS:
            raise EngineError(f"Invalid action {action!r}; expected one of {', '.join(ACTIONS)}")
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        question = await asyncio.to_thread(_question, vault, card)
        if question is None:
            raise EngineError(f"{card} has no pending question")
        questions = _questions(question["params"])
        if action == "accept" and questions:
            expected = [q["question"] for q in questions]
            if not isinstance(content, dict) or set(content) != set(expected) or not all(map(_answered, content.values())):
                raise EngineError("Answer every question with a label or free text: " + "; ".join(expected))
        delivered = await self.client.resolve_elicitation(
            question["session_id"], question["elicitation_id"], content if action == "accept" and questions else None, action=action,
        )
        await asyncio.to_thread(self._clear_question, vault, card, question["elicitation_id"])
        self._publish("question_answered", project, number, card, question["session_id"], elicitation_id=question["elicitation_id"], delivered=delivered)
        return delivered

    @staticmethod
    def _clear_question(vault: PlanVault, card: str, elicitation_id: str) -> bool:
        with VAULT_LOCK:
            current = _question(vault, card)
            if current is None or current["elicitation_id"] != elicitation_id:
                return False
            _set_question(vault, card, None)
            return True

    def _owner(self, session_id: str) -> Owner | None:
        owners = self.owners(session_id)
        if not owners:
            log.warning("Session %s is not responsible for any Plan or card; ignoring its elicitation", session_id)
        return owners[0] if owners else None

    async def _on_elicitation(self, session_id: str, elicitation: dict) -> None:
        """Record the full question on the card (`attention: question`), notify and publish; once per elicitation."""
        owner = self._owner(session_id)
        if owner is None:
            return
        card, question = _label(owner), {"session_id": session_id, **elicitation}

        def record() -> bool:
            with VAULT_LOCK:
                vault = self.registry.plan_vault(owner.project, owner.plan)
                current = _question(vault, card)
                if current is not None and current["elicitation_id"] == question["elicitation_id"]:
                    return False  # already recorded (e.g. before a restart)
                if current is not None:
                    log.warning("%s %s: question %s replaces the unanswered %s", owner.target, card, question["elicitation_id"], current["elicitation_id"])
                _set_question(vault, card, question)
                return True

        if await asyncio.to_thread(record):
            self.notifier.question(owner.project, owner.plan, card, question["params"])
            self._publish("question_asked", owner.project, owner.plan, card, session_id, elicitation_id=question["elicitation_id"])

    async def _on_resolved(self, session_id: str, elicitation_id: str) -> None:
        """A question answered outside Omnimaestro (e.g. in Omnigent), expired or cancelled: clear it."""
        owner = self._owner(session_id)
        if owner is None:
            return
        card = _label(owner)
        vault = self.registry.plan_vault(owner.project, owner.plan)
        if await asyncio.to_thread(self._clear_question, vault, card, elicitation_id):
            self._publish("question_resolved", owner.project, owner.plan, card, session_id, elicitation_id=elicitation_id)
