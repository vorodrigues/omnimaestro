"""The engine authority (SPEC-1-1 "Modelo de execução do motor"): one task, one inbox, decisions without waiting.

The authority is the only writer of the domain state (`plans/`). It takes one message at a time from its FIFO inbox
(user actions, MCP tool calls, ticks, SSE hints, effect results), applies it with local file reads and atomic vault
writes only, and emits effects. Executors run the effects (Omnigent, git, SMTP) concurrently and post their results
back to the inbox; a result emitted for an older `gen` of its target is discarded.

Durable state is the files. Every effect a transition requires is written in the same write as the transition, as an
owed effect (`owed`: message, email, commit), and stays owed until its result confirms it; each type is retried with
backoff on its own, so one never holds another. Derived effects (starting a session, observing one, delivering a held
answer, finishing a Reject) are re-derived from the files at every reconciliation. In memory only: effects in flight,
backoff timers, agent-slot leases and the Plans being rejected (re-read from their `REJECTING` marker at startup).

After every message the authority reconciles the desired state (files) with what runs, and at every tick (and SSE
hint) it also reads the observed sessions again: turn ends come from the snapshot, never from the stream.

Agent slots (`max_concurrent_agents`): a slot is held by each document worked on by its agent (`under_development`,
with a session, no pending question, no held answer, not blocked), each card in Executing or Reviewing that works
(unblocked, no pending question nor held answer, not waiting for a slot after a Retry), each session of a blocked card
whose interrupt is not confirmed yet, each unreadable vault file and each lease (a session start in flight or waiting
for its retry, a held answer being delivered, the replacement of a lost document session). New sessions, Backlog
cards, retried cards and held answers wait for a free slot: held answers first, then by Plan age (`created_at`), the
document before the cards, cards by number. A card keeps its slot from Executing to Reviewing (its evaluator replaces
its idle generator). Messages to an existing session are never gated.

Cards: a Backlog card whose dependencies are Done moves to Executing when a slot is free; its generator session (new
per card, in the card worktree) is reused across iterations; a valid generator final JSON moves it to Reviewing with
a new evaluator session; the evaluator final JSON is the verdict (divergences from the MCP calls are logged). An
approval merges (executor) and moves it to Done; a rejection or a merge conflict sends it back to Executing with
instructions (`iteration` + 1), and the third one blocks it. A card is also blocked after the re-prompts for a final
JSON, the session start attempts or the merge attempts run out, and when its stage times out (suspended while a
question is pending). Blocking owes an interrupt of the card's session, an email and a commit; Retry resumes it. When
every card is Done and no commit is owed, the Plan is published (push and one PR; later commits are only pushed).

Events (EventBus `kind`, data): plan_created (title); session_started (role); spec_submitted, plan_submitted;
spec_approved; plan_approved (cards); regenerated; question_asked, question_answered, question_resolved
(elicitation_id); answer_delivered (elicitation_id, as_message); planner_reprompted (attempt); plan_blocked (reason);
session_gone; email_dropped (kind); plan_rejected (sessions); task_checked (task_id), criterion_set (criterion_id,
result), card_submitted (summary, iteration); card_dispatched; card_retried (instructions, waiting, to); card_resumed;
card_reviewing (divergences); card_evaluated (verdict, divergences); card_rejected (iteration); card_merge_conflict
(iteration, conflicts); card_done (commit); card_reprompted (role, attempt); card_blocked (reason); session_interrupted;
session_orphaned (reason); plan_published (url); plan_pushed; plan_publish_failed (error); message_resent (attempt); spec_alerted
(reason); pull_request_recorded (revision, url), pull_request_merged, pull_request_closed, pull_request_refused (reason): the
PR history; revision_created (revision); revision_rejected (revision, sessions).

`Merge` (SPEC-3, SPEC-3-1): the user merges the PR of the Plan's latest PR record, synchronously; the PR history (one
record per published revision: state `open`, `merged`, `closed` and the refusals) lives in `registry.pr_states`,
outside the vault. A merged Plan is never pushed nor committed again.

Revisions (SPEC-3 "Revisions"): `create_revision` adds revision r = latest + 1 to a Plan whose cards are all Done. The
labels SPEC and PLAN always name the latest revision's documents (the vault resolves them), so the Plan's stage is the
latest revision's and the earlier documents are frozen; its cards continue the Plan's numbering, run as any card and
are published by the same publish (a push to the previous record's PR while GitHub shows it open, else a new PR),
which creates the revision's PR record. `reject` of a revision r >= 2, in Specification or
Planning, removes only its documents (the removal committed) and archives its sessions.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from omnimaestro import agents
from omnimaestro.agent_context import (
    answer_message, evaluator_message, generator_message, planner_message, planner_reprompt_message, rebase_message, rejection_message, reprompt_message,
    retry_message, revision_specifier_message, specifier_message,
)
from omnimaestro.agents import OmnigentSetup
from omnimaestro.awake import KeepAwake
from omnimaestro.config import Config
from omnimaestro.core import cards as rules
from omnimaestro.core.cards import ACTIVE_COLUMNS, EVALUATOR, GENERATOR, PROBLEMS, current_session, interrupted, parse_final_json, retry_to, verdict_recorded, working
from omnimaestro.core.executors import Executors
from omnimaestro.core.hints import HintListener
from omnimaestro.core.model import (
    PLAN, SPEC, Archive, Chat, Command, Commit, DeliverAnswer, Done, Effect, Hint, Interrupt, Key, Merge, MergePullRequest, Message, Observation, Observe,
    PlanKey, PrepareMessage, PreparePlan, Publish, Published, RejectPlan, SendEmail, SendMessage, StartSession, Tick, ToolCall, Wake,
)
from omnimaestro.events import Event, EventBus
from omnimaestro.gitops import UNPUSHED, GitError, card_branch
from omnimaestro.mcp_server import TOOL_RULES, OmnimaestroTools, Owner, ToolError, _text_result
from omnimaestro.notifications import (
    Notification, Notifier, render_card_blocked, render_card_done, render_document_submitted, render_plan_blocked, render_question,
)
from omnimaestro.omnigent_client import Delivery, OmnigentAPIError, OmnigentClient, Outgoing, new_stable_id
from omnimaestro.pr_state import pull_request_view
from omnimaestro.registry import Registry
from omnimaestro.vault import (
    ANSWER_ACTIONS, MAX_ITERATIONS, Card, Document, FrozenFileError, HeldAnswer, LogEntry, OwedEffect, PlanValidationError, PlanVault, VaultError, _read_card,
    now, slugify,
)

log = logging.getLogger(__name__)

MAX_REPROMPTS = 2  # planner turns ended without a valid plan_submit that are re-prompted before the PLAN is blocked
MAX_RESENDS = 2  # resends of a message Omnigent never recorded before its card or PLAN is blocked (SPEC: an alert)
REJECTING = "REJECTING"  # marker file of a Reject in progress, in the Plan folder
MCP_TIMEOUT = 30.0  # seconds an MCP call waits for the authority (tools are idempotent: the agent calls again)
ROLES = {SPEC: ("specifier", agents.SPECIFIER), PLAN: ("planner", agents.PLANNER)}
CARD_AGENTS = {GENERATOR: agents.GENERATOR, EVALUATOR: agents.EVALUATOR}
DEFERRED = object()  # a command whose reply comes with its effect's result
ALL = object()  # observe every session


class EngineError(Exception):
    """Action refused by the engine rules; nothing was changed."""


@dataclass
class Backoff:
    attempts: int
    next_at: float
    first_failed: float


@dataclass
class PlanView:
    """One Plan as its files say, read at the start of a reconciliation."""

    project: str
    number: int
    vault: PlanVault
    stage: str
    spec: Document
    plan: Document | None
    cards: list[Card] = field(default_factory=list)  # read by `_views` only, in execution
    broken: bool = False  # a card file cannot be read
    merged: bool = False  # its PR is merged: never pushed nor committed again

    @property
    def key(self) -> PlanKey:
        return self.project, self.number

    @property
    def label(self) -> str | None:
        """The document of the current stage: SPEC in Specification, PLAN in Planning, none in execution."""
        return {"specification": SPEC, "planning": PLAN}.get(self.stage)

    def document(self, label: str) -> Document | None:
        return self.spec if label == SPEC else self.plan

    @property
    def age(self) -> str:
        return self.spec.created_at or self.spec.updated_at


def _occupies(document: Document | None) -> bool:
    """The active document's agent is working: it holds an agent slot."""
    return document is not None and document.status == "under_development" and bool(document.session_id) and document.attention == "none" and not document.held_answers


def _wants_session(document: Document | None) -> bool:
    return document is not None and document.status == "under_development" and not document.session_id and document.attention != "blocked"


def _questions(params: dict) -> list[dict]:
    """AskUserQuestion questions; empty for other elicitations (tool approvals: Allow = accept, Deny = decline)."""
    return (params.get("ask_user_question") or {}).get("questions") or []


def _answered(value) -> bool:
    values = value if isinstance(value, list) else [value]
    return bool(values) and all(isinstance(v, str) and v.strip() for v in values)


def _question_text(params: dict) -> str:
    return "\n".join(filter(None, [params.get("message") or "", *(q.get("question", "") for q in _questions(params))]))


def _pending(document: Document) -> list[dict]:
    return [q for q in [document.question, *document.queued_questions] if q]


def _set_questions(document: Document, questions: list[dict]) -> None:
    """The first question is the current one (`attention: question`), the others wait; a blocked PLAN stays blocked."""
    document.question, document.queued_questions = (questions[0] if questions else None), questions[1:]
    if document.attention != "blocked":
        document.attention = "question" if questions else "none"


def _epoch(stamp: str | None) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp() if stamp else None
    except ValueError:
        return None


def _outgoing(last: dict) -> Outgoing:
    """The Outgoing of a recorded `last_message` (which also carries its `kind` and resend `attempt`)."""
    return Outgoing(last["session_id"], last["text"], last["stable_id"], last.get("after"))


def _owe(effect_type: str, gen: int, **data) -> OwedEffect:
    effect_id = new_stable_id() if effect_type == "message" else f"{effect_type}-{secrets.token_hex(6)}"
    return OwedEffect(effect_type, effect_id, gen, data)


def _require_review(label: str, document: Document | None, expected_updated_at: str | None, *, blocked_ok: bool = False) -> Document:
    reviewable = document is not None and (document.status == "under_review" or (blocked_ok and document.attention == "blocked"))
    if not reviewable:
        status = document.status if document else "not written yet"
        raise EngineError(f"The {label} is {status}; Approve and Regenerate apply only to a {label} under review")
    if expected_updated_at is not None and document.updated_at != expected_updated_at:
        raise EngineError(f"The {label} changed since it was opened (updated at {document.updated_at}); review it again")
    return document


class Engine:
    """Public API (every action returns after its validation and intent write, before any effect): create_plan,
    approve, regenerate, reject, chat, answer, retry, merge; tool_call for the MCP server; active_sessions for the UI."""

    def __init__(
        self, registry: Registry, events: EventBus, notifier: Notifier, client: OmnigentClient, setup: OmnigentSetup, config: Config,
        tools: OmnimaestroTools, *, reconnect_delay: float = 1.0,
    ):
        self.registry = registry
        self.events = events
        self.notifier = notifier
        self.client = client
        self.setup = setup
        self.config = config
        self.tools = tools
        self.executors = Executors(registry, client, setup, notifier)
        self.hints = HintListener(client, self._hint, reconnect_delay=reconnect_delay)
        self.inbox: asyncio.Queue[Message] = asyncio.Queue()
        self.inflight: dict[str, Effect] = {}
        self.backoff: dict[str, Backoff] = {}
        self.leases: dict[Key, str] = {}  # target -> why it holds an agent slot (start | answer | replacement)
        self.clocks: dict[Key, list] = {}  # card -> stage clock [column, seconds consumed, running since]
        self.clock: Callable[[], float] = time.monotonic  # time of the stage clocks and `message_grace` (tests set a fake one)
        self.sent: dict[str, float] = {}  # stable id of a delivered message -> when its send was confirmed (`self.clock`)
        self.rejecting: set[PlanKey] = set()
        self.on_step: Callable[[Message], None] | None = None  # observer of each applied message (tests)
        self._hinted: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._authority: asyncio.Task | None = None
        self._ticker: asyncio.Task | None = None
        self.awake = KeepAwake()  # held while an agent slot is in use (SPEC-3 "Máquina acordada")

    # --- Lifecycle ----------------------------------------------------------------

    async def start(self) -> None:
        """Start the authority and the tick; the first tick is the startup reconciliation (in the background)."""
        if self._authority is None:
            self._loop = asyncio.get_running_loop()
            self._authority = asyncio.create_task(self._run(), name="engine-authority")
            self._ticker = asyncio.create_task(self._tick(), name="engine-tick")

    async def close(self) -> None:
        tasks = [task for task in (self._authority, self._ticker, *self._tasks) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.hints.close()
        self.awake.release()
        while not self.inbox.empty():
            message = self.inbox.get_nowait()
            if isinstance(message, (Command, ToolCall)) and not message.reply.done():
                message.reply.set_exception(EngineError("The engine stopped"))
        self._authority = self._ticker = None

    async def _tick(self) -> None:
        while True:
            self.inbox.put_nowait(Tick())
            await asyncio.sleep(self.config.tick_interval)

    def _hint(self, session_id: str) -> None:
        if session_id not in self._hinted and f"observe:{session_id}" not in self.inflight:
            self._hinted.add(session_id)
            self.inbox.put_nowait(Hint(session_id))

    # --- Public API -----------------------------------------------------------------

    async def _command(self, name: str, **args):
        reply = asyncio.get_running_loop().create_future()
        self.inbox.put_nowait(Command(name, args, reply))
        return await reply

    async def create_plan(self, project: str, title: str, description: str) -> PlanVault:
        """Branch, Plan worktree and SPEC.md (`under_development`); returns once SPEC.md is written. The specifier
        session starts when an agent slot is free, with the description as its first message."""
        return await self._command("create_plan", project=project, title=title, description=description)

    async def approve(self, project: str, number: int, card: str, edits: str | None = None, *, expected_updated_at: str | None = None) -> None:
        """Save the edits (empty = none) and freeze the document, its commit owed: SPEC -> Planning (the planner starts
        when a slot is free), PLAN -> cards in Backlog. Refused unless under review and, given `expected_updated_at`,
        unchanged since the user saw it; PlanValidationError for edits that break the PLAN."""
        return await self._command("approve", project=project, number=number, card=card, edits=edits, expected_updated_at=expected_updated_at)

    async def regenerate(
        self, project: str, number: int, card: str, instructions: str, edits: str | None = None, *, expected_updated_at: str | None = None,
    ) -> None:
        """Save the edits, set the status back to `under_development` and owe exactly `instructions` to the responsible
        session. Refused without instructions. Also resumes a blocked PLAN."""
        return await self._command(
            "regenerate", project=project, number=number, card=card, instructions=instructions, edits=edits, expected_updated_at=expected_updated_at,
        )

    async def reject(self, project: str, number: int, revision: int | None = None) -> int | None:
        """Reject the latest revision r >= 2 while in Specification or Planning and return r: its documents are removed
        (the removal commit owed) and its sessions archived; the Plan is back to the previous revision. Revision 1: mark
        the Plan as being rejected (`REJECTING`); its sessions are archived and its files, worktrees and branches removed
        in the background (`plan_rejected` when done; finished at startup if interrupted) and None is returned.
        `revision` (optional) names the revision the user rejects: one already removed is a no-op (returns it)."""
        return await self._command("reject", project=project, number=number, revision=revision)

    async def chat(self, project: str, number: int, card: str, text: str) -> str:
        """Send `text` to the card's current session (not owed, never gated); returns the session id once sent."""
        return await self._command("chat", project=project, number=number, card=card, text=text)

    async def answer(
        self, project: str, number: int, card: str, content: dict | None = None, *, action: str = "accept", elicitation_id: str | None = None,
    ) -> None:
        """Record the user's answer to a pending question (the current one unless `elicitation_id` names another) and
        clear it; the answer is held until an agent slot is free, then delivered (as a message if the question expired).

        AskUserQuestion: `content` maps every question text to a label or free text (a list when multiSelect).
        Other elicitations (tool approvals): `action` accept (Allow) or decline (Deny), no content.
        """
        return await self._command("answer", project=project, number=number, card=card, content=content, action=action, elicitation_id=elicitation_id)

    async def retry(self, project: str, number: int, card: str, instructions: str | None = None) -> None:
        return await self._command("retry", project=project, number=number, card=card, instructions=instructions)

    async def merge(self, project: str, number: int) -> dict:
        """Merge the PR of the Plan's latest PR record and return {state (`refused` with the appended refusal), refusal}
        once recorded. A Plan already `merged` or `closed` is left as it is; refused while a revision is in progress, the
        Plan has commits not pushed yet (or owed) or another Merge of it runs."""
        return await self._command("merge", project=project, number=number)

    async def create_revision(self, project: str, number: int, feedback: str | None, instructions: str | None) -> int:
        """Start revision r = latest + 1 (SPEC `under_development`; the Plan back in Specification) and return r; its
        specifier starts when a slot is free, briefed with the feedback and instructions. Refused without either, while
        a revision is in progress (a card not Done, or a commit or push owed) or once the PR is merged or closed."""
        return await self._command("create_revision", project=project, number=number, feedback=feedback, instructions=instructions)

    async def tool_call(self, session_id: str | None, name: str, arguments: dict) -> dict:
        """An MCP tools/call, applied by the authority; returns the MCP CallToolResult."""
        reply = asyncio.get_running_loop().create_future()
        self.inbox.put_nowait(ToolCall(session_id, name, arguments, reply))
        try:
            return await asyncio.wait_for(asyncio.shield(reply), MCP_TIMEOUT)
        except TimeoutError:
            return _text_result("Omnimaestro is busy; call the tool again with the same arguments.", error=True)

    def active_sessions(self) -> int:
        """Agent slots in use (see the module docstring)."""
        views, unreadable = self._views()
        return self._in_use(views, unreadable)

    # --- Authority ------------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            message = await self.inbox.get()
            try:
                observe = self._step(message)
            except Exception:
                log.exception("Engine: applying %s failed", type(message).__name__)
                observe = None
            try:
                self._reconcile(observe)
            except Exception:
                log.exception("Engine: reconciliation failed; the next message or tick reconciles again")
            if self.on_step is not None:
                self.on_step(message)

    def _step(self, message: Message):
        """Apply one message; returns the sessions to observe in the following reconciliation."""
        if isinstance(message, Tick):
            return ALL
        if isinstance(message, Hint):
            self._hinted.discard(message.session_id)
            return {message.session_id}
        if isinstance(message, Command):
            self._answer(message.reply, lambda: getattr(self, f"_cmd_{message.name}")(message.reply, **message.args))
        elif isinstance(message, ToolCall):
            self._answer(message.reply, lambda: self._tool(message.session_id, message.name, message.arguments))
        elif isinstance(message, Done):
            self.inflight.pop(message.effect.id, None)
            getattr(self, f"_done_{type(message.effect).__name__}")(message.effect, message.result, message.error)
        return None

    @staticmethod
    def _answer(reply: asyncio.Future, apply: Callable[[], Any]) -> None:
        try:
            result = apply()
        except (EngineError, VaultError, PlanValidationError, GitError) as error:
            if not reply.done():
                reply.set_exception(error)
            return
        except Exception as error:
            log.exception("Engine: an action failed")
            if not reply.done():
                reply.set_exception(error)
            return
        if result is not DEFERRED and not reply.done():
            reply.set_result(result)

    def _emit(self, effect: Effect) -> bool:
        if effect.id in self.inflight:
            return False
        self.inflight[effect.id] = effect
        task = asyncio.create_task(self._execute(effect), name=effect.id)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _execute(self, effect: Effect) -> None:
        try:
            result = await self.executors.run(effect)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.inbox.put_nowait(Done(effect, error=error))
            return
        self.inbox.put_nowait(Done(effect, result))

    def _publish(self, kind: str, key: Key | PlanKey, session: str | None = None, **data) -> None:
        self.events.publish(Event(kind, key[0], key[1], key[2] if len(key) > 2 else None, session, data))

    # --- Backoff --------------------------------------------------------------------

    def _due(self, effect_id: str) -> bool:
        backoff = self.backoff.get(effect_id)
        return backoff is None or self._loop.time() >= backoff.next_at

    def _retry_later(self, effect_id: str, what: str, error: object) -> Backoff:
        """Count a failed attempt and wake the authority when the next one is due: min(base * factor^(n-1), max)."""
        config, current = self.config, self._loop.time()
        backoff = self.backoff.get(effect_id) or Backoff(0, current, current)
        backoff.attempts += 1
        delay = min(config.session_start_base_delay * config.session_start_backoff_factor ** (backoff.attempts - 1), config.session_start_max_delay)
        backoff.next_at = current + delay
        self.backoff[effect_id] = backoff
        log.warning("%s failed (attempt %d), retrying in %gs: %s", what, backoff.attempts, delay, error)
        self._loop.call_later(delay, self.inbox.put_nowait, Wake())
        return backoff

    def _succeeded(self, effect_id: str) -> None:
        self.backoff.pop(effect_id, None)

    # --- Reading the files ------------------------------------------------------------

    def _views(self) -> tuple[list[PlanView], set[str]]:
        """Every Plan as its files say, and the vault files that cannot be read (each holds an agent slot)."""
        views, unreadable = [], set(self.registry.index.errors)
        for project in self.registry.projects:
            for path in self.registry.plan_dirs(project):
                vault = PlanVault(path, project, self.registry.index)
                if (path / REJECTING).exists():
                    self.rejecting.add((project, vault.number))
                try:
                    view = PlanView(project, vault.number, vault, vault.stage(), vault.read_spec(), vault.read_plan())
                    view.merged = self._pull_request(vault)["state"] == "merged"
                except VaultError as error:
                    log.warning("Engine: skipping an unreadable Plan: %s", error)
                    unreadable.add(str(path))
                    continue
                views.append(view)
                for card_path in sorted(vault.cards_dir.glob("CARD-*.md")) if view.stage == "execution" and vault.cards_dir.is_dir() else []:
                    try:
                        view.cards.append(_read_card(card_path))
                    except VaultError as error:
                        log.warning("Engine: skipping an unreadable card: %s", error)
                        unreadable.add(str(card_path))
                        view.broken = True
        return views, unreadable

    def _pull_request(self, vault: PlanVault) -> dict:
        """The Plan's PR as derived from its latest record (pr_state.pull_request_view)."""
        return pull_request_view(self.registry.pr_states.history(vault), vault.revision)

    def _view(self, project: str, number: int) -> PlanView | None:
        try:
            vault = self.registry.plan_vault(project, number)
            return PlanView(project, number, vault, vault.stage(), vault.read_spec(), vault.read_plan())
        except VaultError:
            return None

    def _plan(self, project: str, number: int) -> PlanView:
        """The Plan a user action targets."""
        if project not in self.registry.projects:
            raise EngineError(f"Unknown Project {project!r}")
        if (project, number) in self.rejecting:
            raise EngineError(f"{project} PLAN-{number:03d} is being rejected")
        view = self._view(project, number)
        if view is None:
            self.registry.plan_vault(project, number)  # raises the VaultError naming what is missing
            raise EngineError(f"{project} PLAN-{number:03d} cannot be read")
        return view

    # --- Reconciliation ---------------------------------------------------------------

    @staticmethod
    def _guarded(what: str, apply: Callable[[], Any]) -> None:
        """One Plan's failure is logged and left to the next reconciliation; it never stops the others."""
        try:
            apply()
        except Exception:
            log.exception("Engine: %s failed; tried again at the next reconciliation", what)

    def _reconcile(self, observe) -> None:
        views, unreadable = self._views()
        live = []
        for view in views:
            if view.key in self.rejecting:
                self._guarded(f"rejecting {view.project} {view.vault.id}", lambda: self._emit_reject(view))
            else:
                self._guarded(f"completing the files of {view.project} {view.vault.id}", lambda: self._ensure_files(view))
                live.append(view)
        for view in live:
            for label in (SPEC, PLAN):
                document = view.document(label)
                if document is not None:
                    live_session = document.session_id if label == view.label else None
                    self._guarded(f"the owed effects of {view.project} {view.vault.id} {label}", lambda: self._emit_owed(view, label, document, live_session))
        self._schedule(live, unreadable)
        self.awake.hold(self._in_use(live, unreadable) > 0)
        observed: dict[str, Observe] = {}
        for view in live:
            document = view.document(view.label) if view.label else None
            if document is not None and document.session_id:
                key = (view.project, view.number, view.label)
                observed[document.session_id] = Observe(key, document.gen, document.session_id, self._watched_turn(view.label, document))
            for card in view.cards:
                self._guarded(f"reconciling {view.project} {view.vault.id} {card.id}", lambda: self._reconcile_card(view, card, observed))
            self._guarded(f"the publish of {view.project} {view.vault.id}", lambda: self._owe_publish(view, observe is ALL))
        self.hints.follow(set(observed))
        if observe is not None:
            for session, effect in observed.items():
                if observe is ALL or session in observe:
                    self._emit(effect)

    def _ensure_files(self, view: PlanView) -> PlanView:
        """Planning without PLAN.md gets it (stopped right after the SPEC approval); an approved PLAN without its cards
        gets them (stopped between the approval and the card files)."""
        vault = view.vault
        if view.stage == "planning" and view.plan is None:
            view.plan = vault.update_document(PLAN, lambda document: setattr(document, "gen", 1))
        elif view.stage == "execution" and not vault.cards_created():
            try:
                cards = vault.create_cards()
                self._publish("plan_approved", (view.project, view.number, PLAN), view.plan.session_id, cards=[card.id for card in cards])
            except (OSError, VaultError):
                log.exception("%s %s: creating the cards failed; tried again at the next reconciliation", view.project, vault.id)
        return view

    @staticmethod
    def _watched_turn(label: str, document: Document) -> Outgoing | None:
        """The engine message whose turn end matters: the planner's, while it owes a valid plan_submit; the specifier's
        only until it shows up recorded (a turn without spec_submit is normal)."""
        last = document.last_message
        if not last or last.get("session_id") != document.session_id:
            return None
        if document.status != "under_development" or document.attention != "none" or document.held_answers:
            return None
        if any(effect.type == "message" for effect in document.owed):
            return None
        return _outgoing(last)

    def _emit_owed(self, view: PlanView, label: str, target: Document | Card, live_session: str | None) -> None:
        """Emit the owed effects of a document or card that are due: the first owed message (messages to a session go
        in order, once it is `live_session`: the one that may get messages now), every email and interrupt, one commit
        of the Plan at a time, and the publish once the Plan can be published."""
        key = (view.project, view.number, label)
        first_message = True
        for effect in target.owed:
            if effect.id in self.inflight or not self._due(effect.id):
                first_message = first_message and effect.type != "message"
                continue
            if effect.type == "message":
                if not first_message:
                    continue
                first_message = False
                session = effect.data.get("session_id")
                if not session or session != live_session:
                    continue  # waits for the session to start (or to be free to take messages)
                if not effect.data.get("prepared"):
                    self._emit(PrepareMessage(key, effect.id, session))
                else:
                    self._emit(SendMessage(key, Outgoing(session, effect.data["text"], effect.id, effect.data.get("after"))))
            elif effect.type == "email":
                notification = self._notification(view, label, target, effect)
                if notification is None:
                    view.vault.settle_effect(label, effect.id)
                else:
                    self._emit(SendEmail(key, effect.id, notification))
            elif effect.type == "commit":
                transition = effect.data["transition"]
                if view.merged:
                    continue
                if any(isinstance(e, Commit) and e.vault.path == view.vault.path for e in self.inflight.values()):
                    continue
                if transition == "plan_approved" and not view.vault.cards_dir.is_dir():
                    continue
                self._emit(Commit(key, effect.id, view.vault, transition, label if isinstance(target, Card) else None))
            elif effect.type == "interrupt":
                self._emit(Interrupt(key, effect.id, effect.data["session_id"]))
            elif effect.type == "publish" and self._publishable(view) and not view.merged:
                title = f"{view.vault.id}: {view.spec.title or view.vault.slug}"
                self._emit(Publish(key, effect.id, view.vault, title, rules.pr_body(view.vault, view.spec, view.cards)))

    def _notification(self, view: PlanView, label: str, target: Document | Card, effect: OwedEffect) -> Notification | None:
        base, kind = self.notifier.base_url, effect.data.get("kind")
        try:
            if kind in ("spec_submitted", "plan_submitted"):
                return render_document_submitted(base, view.project, view.number, label, target)
            if kind == "question":
                return render_question(base, view.project, view.number, label, effect.data.get("params") or {})
            if kind == "plan_blocked":
                return render_plan_blocked(base, view.project, view.number, effect.data.get("reason") or "")
            if kind == "card_done":
                return render_card_done(base, view.project, view.number, target)
            if kind == "card_blocked":
                return render_card_blocked(base, view.project, view.number, target, effect.data.get("reason") or "")
        except Exception:
            log.exception("%s PLAN-%03d %s: the %s email cannot be rendered; dropped", view.project, view.number, label, kind)
            return None
        log.error("%s PLAN-%03d %s: unknown email kind %r; dropped", view.project, view.number, label, kind)
        return None

    def _in_use(self, live: list[PlanView], unreadable: set[str]) -> int:
        holders = {(v.project, v.number, v.label) for v in live if v.label and _occupies(v.document(v.label))}
        cards = sum(rules.slots(card) for view in live for card in view.cards)
        return len(holders | set(self.leases)) + cards + len(unreadable)

    def _schedule(self, live: list[PlanView], unreadable: set[str]) -> None:
        """Deliver the held answers, start the document sessions, move the Backlog cards to Executing and resume the
        retried cards that fit in the free agent slots, in queue order."""
        wants = []  # (priority, Plan age, project, number, card order, key, held answer | "session" | "dispatch" | "resume")
        for view in live:
            order = (view.age, view.project, view.number)
            if view.label is not None:
                key, document = (view.project, view.number, view.label), view.document(view.label)
                wants += [(0, *order, "", key, answer) for answer in document.held_answers]
                if _wants_session(document):
                    wants.append((1, *order, "", key, "session"))
            done = {card.id for card in view.cards if card.column == "done"}
            for card in view.cards:
                key = (view.project, view.number, card.id)
                wants += [(0, *order, card.id, key, answer) for answer in card.held_answers]
                if card.column == "backlog" and all(dependency in done for dependency in card.depends_on):
                    wants.append((1, *order, card.id, key, "dispatch"))
                elif card.awaiting_slot and card.column in ACTIVE_COLUMNS and card.attention != "blocked":
                    wants.append((1, *order, card.id, key, "resume"))
        leased = {want[5] for want in wants if isinstance(want[6], HeldAnswer) or want[6] == "session"}
        for key in [k for k in self.leases if k not in leased]:
            del self.leases[key]
        free = self.config.max_concurrent_agents - self._in_use(live, unreadable)
        views = {view.key: view for view in live}
        for *_, key, what in sorted(wants, key=lambda want: want[:5]):
            view = views[key[:2]]
            if what in ("dispatch", "resume"):
                if free > 0:
                    free -= 1
                    card = self._dispatch_card(view, key[2], what)
                    view.cards = [card if c.id == card.id else c for c in view.cards]
                continue
            effect = DeliverAnswer(key, what) if isinstance(what, HeldAnswer) else self._start_effect(view)
            if effect.id in self.inflight or not self._due(effect.id):
                continue
            if key not in self.leases:
                if free <= 0:
                    continue
                free -= 1
                self.leases[key] = "answer" if isinstance(what, HeldAnswer) else "start"
            self._emit(effect)

    def _start_effect(self, view: PlanView) -> StartSession:
        label = view.label
        _, agent = ROLES[label]
        title = f"{view.project} {view.vault.id} {label}: {view.spec.title or view.vault.slug}"
        worktree = self.registry.gits[view.project].plan_worktree(view.number)
        document = view.document(label)
        known = frozenset(filter(None, [document.session_id, document.briefed_session, *self._earlier_sessions(view.vault)]))
        return StartSession((view.project, view.number, label), document.gen, agent, worktree, title, known, _epoch(view.spec.created_at))

    def _reconcile_card(self, view: PlanView, card: Card, observed: dict[str, Observe]) -> None:
        """Stage timeout, then what the card's files ask for: the merge of an approved card, its session start, or the
        observation of its session; then its owed effects."""
        card = self._stage_clock(view, card)
        key = (view.project, view.number, card.id)
        session = current_session(card)
        live_session = None
        if card.column in ACTIVE_COLUMNS and card.attention != "blocked" and not card.awaiting_slot:
            if verdict_recorded(card):
                if card.log[-1].verdict == "approved" and self._due(f"merge:{'/'.join(map(str, key))}"):
                    self._emit(Merge(key, card.gen, view.vault))
            elif session is None:
                effect = self._card_start_effect(view, card)
                if not interrupted(card) and self._due(effect.id):  # a previous session is stopped (or orphaned) first
                    self._emit(effect)
            else:
                observed[session] = Observe(key, card.gen, session, self._watched_card_turn(card, session), texts=True)
                live_session = session if session not in interrupted(card) else None
        self._emit_owed(view, card.id, card, live_session)

    def _stage_clock(self, view: PlanView, card: Card) -> Card:
        """Block a card whose stage ran out of time; the clock runs only while its agent works in a session (in memory:
        a restart starts it again)."""
        key = (view.project, view.number, card.id)
        if card.column not in ACTIVE_COLUMNS or card.attention == "blocked":
            self.clocks.pop(key, None)
            return card
        current, clock = self.clock(), self.clocks.get(key)
        if clock is None or clock[0] != card.column:
            clock = self.clocks[key] = [card.column, 0.0, None]  # column, seconds consumed, running since
        runs = working(card) and current_session(card) is not None
        if runs and clock[2] is None:
            clock[2] = current
        elif not runs and clock[2] is not None:
            clock[1], clock[2] = clock[1] + current - clock[2], None
        timeout = self.config.executing_timeout if card.column == "executing" else self.config.reviewing_timeout
        if clock[1] + (current - clock[2] if clock[2] is not None else 0.0) < timeout:
            return card
        return self._block_card(view, card.id, f"{card.column.capitalize()} exceeded its timeout of {timeout:g} seconds.")

    @staticmethod
    def _earlier_sessions(vault: PlanVault) -> list[str]:
        """The document sessions of the revisions before the latest (labelled SPEC or PLAN too: never adopted)."""
        documents = [d for r in vault.revisions()[:-1] for d in (vault.read_spec(r), vault.read_plan(r)) if d is not None]
        return [s for d in documents for s in (d.session_id, d.briefed_session) if s]

    def _card_start_effect(self, view: PlanView, card: Card) -> StartSession:
        role = rules.role(card)
        review = f" review {len(card.evaluator_session_ids) + 1}" if role == EVALUATOR else ""
        title = f"{view.project} {view.vault.id} {card.id}{review}: {card.title}"
        worktree = self.registry.gits[view.project].card_worktree(view.number, card.id)
        known = frozenset(filter(None, [card.generator_session_id, *card.evaluator_session_ids, *card.briefed_sessions]))
        return StartSession((view.project, view.number, card.id), card.gen, CARD_AGENTS[role], worktree, title, known, _epoch(view.spec.created_at))

    def _dispatch_card(self, view: PlanView, card_id: str, what: str) -> Card:
        """A free slot: a Backlog card moves to Executing, or a retried card resumes."""

        def dispatch(c: Card) -> None:
            if what == "dispatch":
                c.column, c.branch = "executing", card_branch(view.number, c.id)
            c.awaiting_slot = False

        card = self._transition(view, card_id, dispatch)
        self._publish("card_dispatched" if what == "dispatch" else "card_resumed", (view.project, view.number, card_id))
        return card

    @staticmethod
    def _watched_card_turn(card: Card, session: str) -> Outgoing | None:
        """The engine message whose turn end moves the card: the latest one delivered to its working session, while
        nothing else is owed to it and the current review has no verdict yet."""
        last = card.last_message
        if not last or last.get("session_id") != session or not working(card) or verdict_recorded(card):
            return None
        if any(effect.type == "message" for effect in card.owed):
            return None
        return _outgoing(last)

    def _publishable(self, view: PlanView) -> bool:
        """Every card is Done and no commit of the Plan is owed (the PR holds the last vault commit)."""
        targets = [view.spec, view.plan, *view.cards]
        return (
            bool(view.cards) and not view.broken and all(card.column == "done" for card in view.cards)
            and not any(effect.type == "commit" for target in targets if target is not None for effect in target.owed)
        )

    def _owe_publish(self, view: PlanView, tick: bool) -> None:
        """A complete Plan whose latest revision has no PR record nor owed publish (e.g. finished by an older engine) owes
        one, on its last card; at every tick, a published Plan pushes the commits made since its PR, if any."""
        if view.merged or not view.cards or any(effect.type == "publish" for card in view.cards for effect in card.owed) or not self._publishable(view):
            return
        last = view.cards[-1]
        if not self._pull_request(view.vault)["current"]:
            self._bookkeeping(view, last.id, lambda c: c.owed.append(_owe("publish", c.gen)))
        elif tick:
            key = (view.project, view.number, last.id)
            effect = Publish(key, "", view.vault, "", "")  # nothing owed: a check, then a push only if needed
            if self._due(effect.id):
                self._emit(effect)

    def _emit_reject(self, view: PlanView) -> None:
        sessions = [view.spec.session_id, view.plan and view.plan.session_id, *self._earlier_sessions(view.vault)]
        for card in view.vault.list_cards(strict=False):
            sessions += [card.generator_session_id, *card.evaluator_session_ids]
        effect = RejectPlan(view.key, view.vault, list(dict.fromkeys(filter(None, sessions))))
        if self._due(effect.id):
            self._emit(effect)

    # --- Writes -----------------------------------------------------------------------

    def _transition(self, view: PlanView, label: str, mutate: Callable) -> Document | Card:
        """One transition of a document or card: `mutate`, `gen` + 1 and `updated_at`, in one write."""

        def apply(target) -> None:
            mutate(target)
            target.gen += 1

        if label in (SPEC, PLAN):
            return view.vault.update_document(label, apply)
        return view.vault.update_card(label, apply)

    @staticmethod
    def _bookkeeping(view: PlanView, label: str, mutate: Callable) -> Document | Card:
        if label in (SPEC, PLAN):
            return view.vault.update_document(label, mutate, bookkeeping=True)
        return view.vault.update_card(label, mutate, bookkeeping=True)

    @staticmethod
    def _target(view: PlanView, label: str) -> Document | Card | None:
        """SPEC.md, PLAN.md or the card file (None when it cannot be read)."""
        if label in (SPEC, PLAN):
            return view.document(label)
        try:
            return view.vault.read_card(label)
        except VaultError:
            return None

    def _message(self, gen: int, session_id: str | None, text: str, kind: str, *, fresh: bool = False, attempt: int = 0) -> OwedEffect:
        """A new owed message; to a just created session (`fresh`) it needs no `after` read first (the session has no item).
        `attempt`: the resend number of a message Omnigent never recorded."""
        effect = _owe("message", gen, session_id=session_id, text=text, kind=kind, prepared=fresh, after=None, **({"attempt": attempt} if attempt else {}))
        self.executors.fresh.add(effect.id)
        return effect

    def _email(self, gen: int, kind: str, **data) -> list[OwedEffect]:
        """An owed email, unless no channel is configured (notifications in the UI only)."""
        return [_owe("email", gen, kind=kind, **data)] if self.notifier.channels else []

    # --- Commands ---------------------------------------------------------------------

    def _cmd_create_plan(self, reply, project: str, title: str, description: str):
        title, description = title.strip(), description.strip()
        if not title or not description:
            raise EngineError("A Plan needs a title and an initial description")
        if project not in self.registry.projects:
            raise EngineError(f"Unknown Project {project!r}")
        self._emit(PreparePlan(project, title, description, reply))
        return DEFERRED

    def _cmd_approve(self, reply, project: str, number: int, card: str, edits: str | None, expected_updated_at: str | None):
        if card not in (SPEC, PLAN):
            raise EngineError(f"Approve applies to SPEC or PLAN, not {card}")
        view = self._plan(project, number)
        document = _require_review(card, view.document(card), expected_updated_at)
        edits = edits if edits and edits.strip() else None
        transition = "spec_approved" if card == SPEC else "plan_approved"

        def approve(d: Document) -> None:
            d.body = edits if edits is not None else d.body
            d.status, d.last_message, d.held_answers = "approved", None, []
            _set_questions(d, [])
            d.owed = [e for e in d.owed if e.type != "message"]
            if self.registry.versioning:
                d.owed.append(_owe("commit", d.gen + 1, transition=transition))

        self._transition(view, card, approve)
        key = (project, number, card)
        if card == SPEC:
            view.vault.update_document(PLAN, lambda d: setattr(d, "gen", max(d.gen, 1)))  # the PLAN card, waiting for its planner
            self._publish("spec_approved", key, document.session_id)
            return None
        try:
            cards = [c.id for c in view.vault.create_cards()]
        except (OSError, VaultError):
            log.exception("%s %s: creating the cards failed; tried again at the next reconciliation", project, view.vault.id)
            cards = []
        self._publish("plan_approved", key, document.session_id, cards=cards)
        return None

    def _cmd_regenerate(self, reply, project: str, number: int, card: str, instructions: str, edits: str | None, expected_updated_at: str | None):
        if card not in (SPEC, PLAN):
            raise EngineError(f"Regenerate applies to SPEC or PLAN, not {card}")
        if not instructions or not instructions.strip():
            raise EngineError("Regenerate needs instructions for the agent; nothing was sent")
        view = self._plan(project, number)
        document = _require_review(card, view.document(card), expected_updated_at, blocked_ok=card == PLAN)
        edits = edits if edits and edits.strip() else None

        def reopen(d: Document) -> None:
            d.body = edits if edits is not None else d.body
            d.status, d.reprompts, d.blocked_reason = "under_development", 0, None
            if d.attention == "blocked":
                d.attention = "question" if d.question else "none"
            d.owed.append(self._message(d.gen + 1, d.session_id, instructions, "instructions"))

        self._transition(view, card, reopen)
        self._publish("regenerated", (project, number, card), document.session_id)
        return None

    def _cmd_reject(self, reply, project: str, number: int, revision: int | None = None):
        if project not in self.registry.projects:
            raise EngineError(f"Unknown Project {project!r}")
        vault = self.registry.plan_vault(project, number)
        state = self._pull_request(vault)["state"]
        if state in ("merged", "closed"):
            raise EngineError(f"{project} {vault.id}: its pull request is {state}; it cannot be rejected")
        latest = vault.revision
        if revision is not None and revision > latest:
            return revision  # already rejected: nothing changes
        if revision is not None and revision != latest:
            raise EngineError(f"{project} {vault.id}: revision {revision} is not the latest one ({latest}); it cannot be rejected")
        if latest > 1:
            return self._reject_revision(self._plan(project, number), latest)
        marker = vault.path / REJECTING
        if not marker.exists():
            marker.write_text("")
        self.rejecting.add((project, number))
        return None

    def _reject_revision(self, view: PlanView, revision: int) -> int:
        """Remove the documents of the latest revision r >= 2 (Specification or Planning only), owe the commit of the
        removal on the previous revision's PLAN and archive the revision's sessions."""
        if view.stage == "execution":
            raise EngineError(f"{view.project} {view.vault.id}: the PLAN of revision {revision} is approved; the revision can no longer be rejected")
        sessions = [s for d in (view.spec, view.plan) if d is not None for s in (d.session_id, d.briefed_session) if s]
        view.vault.remove_revision(revision)
        if self.registry.versioning:
            view.vault.update_document(PLAN, lambda d: d.owed.append(_owe("commit", d.gen, transition="revision_rejected")), bookkeeping=True)
        for session in dict.fromkeys(sessions):
            self._emit(Archive(session))
        self._publish("revision_rejected", view.key, revision=revision, sessions=list(dict.fromkeys(sessions)))
        return revision

    def _cmd_merge(self, reply, project: str, number: int):
        view = self._plan(project, number)
        pr = self._pull_request(view.vault)
        if pr["state"] is None:
            raise EngineError(f"{project} {view.vault.id} has no pull request yet")
        if pr["state"] in ("merged", "closed"):
            return {"state": pr["state"], "refusal": None}  # already merged or closed: nothing changes
        if not pr["current"] or view.stage != "execution":
            raise EngineError(f"{project} {view.vault.id}: a revision is in progress")
        cards = view.vault.list_cards(strict=False)
        if any(effect.type in ("commit", "publish") for target in [view.spec, view.plan, *cards] if target is not None for effect in target.owed):
            raise EngineError(UNPUSHED)
        effect = MergePullRequest(view.key, pr["url"], reply)
        if effect.id in self.inflight:
            raise EngineError(f"{project} {view.vault.id}: a Merge is already running")
        self._emit(effect)
        return DEFERRED

    def _cmd_create_revision(self, reply, project: str, number: int, feedback: str | None, instructions: str | None):
        if not (feedback or "").strip() and not (instructions or "").strip():
            raise EngineError("A revision needs the PR feedback or instructions")
        view = self._plan(project, number)
        state = self._pull_request(view.vault)["state"]
        if state in ("merged", "closed"):
            raise EngineError(f"{project} {view.vault.id}: its pull request is {state}; no revision can be created")
        cards = view.vault.list_cards(strict=False)
        if view.stage != "execution" or not cards or any(card.column != "done" for card in cards):
            raise EngineError(f"{project} {view.vault.id}: a revision is in progress")
        if any(effect.type in ("commit", "publish") for target in [view.spec, view.plan, *cards] if target is not None for effect in target.owed):
            raise EngineError(UNPUSHED)
        revision = view.vault.create_revision(feedback, instructions)
        self._publish("revision_created", (project, number, SPEC), revision=revision)
        return revision

    def _cmd_chat(self, reply, project: str, number: int, card: str, text: str):
        if not text.strip():
            raise EngineError("Empty chat message")
        view = self._plan(project, number)
        if card in (SPEC, PLAN):
            session = getattr(view.document(card), "session_id", None)
        else:
            target = view.vault.read_card(card)
            session = target.current_evaluator if target.column == "reviewing" else target.generator_session_id
        if session is None:
            raise EngineError(f"{card} has no agent session yet")
        self._emit(Chat(session, text, reply, (project, number, card)))
        return DEFERRED

    def _cmd_answer(self, reply, project: str, number: int, card: str, content: dict | None, action: str, elicitation_id: str | None):
        if action not in ANSWER_ACTIONS:
            raise EngineError(f"Invalid action {action!r}; expected one of {', '.join(ANSWER_ACTIONS)}")
        view = self._plan(project, number)
        document = view.document(card) if card in (SPEC, PLAN) else view.vault.read_card(card)
        pending = _pending(document) if document is not None and getattr(document, "column", None) != "done" else []
        question = next((q for q in pending if elicitation_id in (None, q["elicitation_id"])), None)
        if question is None:
            raise EngineError(f"{card} has no pending question" + (f" {elicitation_id}" if elicitation_id else ""))
        asked = _questions(question.get("params") or {})
        if action == "accept" and asked:
            expected = [q["question"] for q in asked]
            if not isinstance(content, dict) or set(content) != set(expected) or not all(map(_answered, content.values())):
                raise EngineError("Answer every question with a label or free text: " + "; ".join(expected))
        held = HeldAnswer(
            question["session_id"], question["elicitation_id"], _question_text(question.get("params") or {}),
            content if action == "accept" and asked else None, action, now(),
        )

        def record(d: Document) -> None:
            _set_questions(d, [q for q in _pending(d) if q["elicitation_id"] != held.elicitation_id])
            d.held_answers.append(held)

        self._transition(view, card, record)
        self._publish("question_answered", (project, number, card), held.session_id, elicitation_id=held.elicitation_id)
        return None

    def _cmd_retry(self, reply, project: str, number: int, card: str, instructions: str | None):
        """A blocked card, `iteration` 0, to where `retry_to` says. Executing: the retry message (and the optional
        instructions) owed to its generator session; it waits for a free agent slot, unless its generator's own interrupt
        still holds one. Reviewing (no verdict): a new review, clean, whose new evaluator gets the instructions in its
        assignment; it waits for a free slot, and its session starts once the previous one's interrupt is settled."""
        if card in (SPEC, PLAN):
            raise EngineError(f"Retry applies to blocked cards, not {card}")
        view = self._plan(project, number)
        current = view.vault.read_card(card)
        if current.attention != "blocked":
            raise EngineError(f"{card} is not blocked; Retry applies only to a blocked card")
        to, instructions = retry_to(current), (instructions or "").strip() or None
        resumed = to == "executing" and current.generator_session_id is not None and current.generator_session_id in interrupted(current)
        text = retry_message(current, instructions)

        def review(c: Card) -> None:
            c.iteration, c.reprompts, c.awaiting_slot, c.attention = 0, 0, True, "none"
            c.review_start, c.last_message, c.held_answers = len(c.evaluator_session_ids), None, []  # the previous review is over
            _set_questions(c, [])  # asked by the previous evaluator
            c.retry_instructions = instructions
            for criterion in c.criteria:
                criterion.result = criterion.evidence = None

        def retry(c: Card) -> None:
            c.iteration, c.column, c.reprompts, c.awaiting_slot = 0, "executing", 0, not resumed
            c.attention = "question" if c.question else "none"
            c.review_start = len(c.evaluator_session_ids)  # a review in progress is over
            c.owed.append(self._message(c.gen + 1, c.generator_session_id, text, "retry"))

        self._transition(view, card, review if to == "reviewing" else retry)
        self._succeeded(f"start:{project}/{number}/{card}")
        self._publish("card_retried", (project, number, card), current.generator_session_id if to == "executing" else None,
                      instructions=instructions, waiting=not resumed, to=to)
        return None

    # --- MCP tools ----------------------------------------------------------------------

    def _tool(self, session_id: str | None, name: str, arguments: dict) -> dict:
        """Validated synchronously against the files; a refused call changes no file and publishes nothing. Repeating an
        identical call succeeds without effects."""
        try:
            if name not in TOOL_RULES:
                raise ToolError(f"Unknown tool: {name}")
            args = OmnimaestroTools._arguments(name, arguments)
            owner = self.tools._owner(session_id, TOOL_RULES[name][0], args.get("card_id"))
            if (owner.project, owner.plan) in self.rejecting:
                raise ToolError(f"{owner.target} is being rejected")
            view = self._view(owner.project, owner.plan)
            if view is None:
                raise ToolError(f"{owner.target} no longer exists")
            OmnimaestroTools._check_files(view.vault, owner, session_id)
            text, data, changed = getattr(self, f"_tool_{name}")(view, owner, **args)
        except PlanValidationError as invalid:
            text = "The PLAN is invalid and was not stored. Fix every error below and submit the complete PLAN again:\n"
            return _text_result(text + "\n".join(f"- {e}" for e in invalid.errors), error=True, structuredContent={"errors": invalid.errors})
        except (ToolError, VaultError) as rejected:
            return _text_result(str(rejected), error=True)
        if changed:
            self.events.publish(Event(TOOL_RULES[name][1], owner.project, owner.plan, owner.card, session_id, data))
        return _text_result(text)

    def _submit(self, view: PlanView, label: str, content: str) -> bool:
        document = view.document(label)
        if document is not None and document.status == "approved":
            raise FrozenFileError(f"{view.vault.id}: {label} is approved and frozen")
        if document is not None and document.status == "under_review" and document.body == content:
            return False

        def submit(d: Document) -> None:
            d.body, d.status, d.reprompts = content, "under_review", 0
            d.owed += self._email(d.gen + 1, "spec_submitted" if label == SPEC else "plan_submitted")

        self._transition(view, label, submit)
        return True

    def _tool_spec_submit(self, view: PlanView, owner: Owner, content: str):
        changed = self._submit(view, SPEC, content)
        return f"SPEC stored for {view.vault.id}; it is now under review by the user.", {}, changed

    def _tool_plan_submit(self, view: PlanView, owner: Owner, content: str):
        changed = self._submit(view, PLAN, content)
        return f"PLAN stored for {view.vault.id}; it is now under review by the user.", {}, changed

    def _tool_card_check_task(self, view: PlanView, owner: Owner, card_id: str, task_id: str):
        card = view.vault.read_card(card_id)
        if any(task.id == task_id and task.done for task in card.tasks):
            return f"{card_id} {task_id} marked as done.", {"task_id": task_id}, False
        text, data = self.tools._card_check_task(view.vault, card_id, task_id)
        return text, data, True

    def _tool_card_set_criterion(self, view: PlanView, owner: Owner, card_id: str, criterion_id: str, result: str, evidence: str):
        card = view.vault.read_card(card_id)
        same = any(c.id == criterion_id and c.result == result and c.evidence == evidence.strip() for c in card.criteria)
        text, data = (f"{card_id} {criterion_id} recorded as {result}.", {"criterion_id": criterion_id, "result": result}) if same else (
            self.tools._card_set_criterion(view.vault, card_id, criterion_id, result, evidence))
        return text, data, not same

    def _tool_card_submit(self, view: PlanView, owner: Owner, card_id: str, summary: str):
        text, data = self.tools._card_submit(view.vault, card_id, summary)
        return text, data, True

    # --- Effect results -----------------------------------------------------------------

    def _done_PreparePlan(self, effect: PreparePlan, result, error) -> None:
        if error is not None:
            if not effect.reply.done():
                effect.reply.set_exception(error)
            return
        number, worktree = result
        project = self.registry.projects[effect.project]
        base = worktree if self.registry.versioning else project.path
        vault = PlanVault.at(base, number, slugify(effect.title), effect.project, self.registry.index)
        try:
            vault.create(title=effect.title, description=effect.description, created_at=now())
        except VaultError as failed:
            if not effect.reply.done():
                effect.reply.set_exception(failed)
            return
        if not effect.reply.done():
            effect.reply.set_result(vault)
        self._publish("plan_created", (effect.project, number, SPEC), title=effect.title)

    def _done_StartSession(self, effect: StartSession, session: str | None, error) -> None:
        key = effect.key
        if key[2] not in (SPEC, PLAN):
            self._card_session_started(effect, session, error)
            return
        if error is not None:
            self._retry_later(effect.id, f"Starting the {effect.agent} session of {key}", error)
            return
        self._succeeded(effect.id)
        view = None if key[:2] in self.rejecting else self._view(*key[:2])
        document = view.document(key[2]) if view is not None and view.label == key[2] else None
        if document is None or document.gen != effect.gen or not _wants_session(document):
            log.info("%s: the session %s started for gen %d is not needed any more; archiving it", key, session, effect.gen)
            self.leases.pop(key, None)
            self._emit(Archive(session))
            return
        workspace = self.registry.gits[key[0]].plan_worktree(key[1])
        target = self.registry.projects[key[0]]
        if key[2] == SPEC and view.vault.revision > 1:
            first = revision_specifier_message(target, view.vault, workspace)
        elif key[2] == SPEC:
            first = specifier_message(target, view.vault, workspace, view.spec.title or view.vault.slug, view.spec.description or view.spec.title or "")
        else:
            first = planner_message(target, view.vault, workspace)

        def assign(d: Document) -> None:
            d.session_id, d.last_message, d.briefed_session = session, None, None
            retargeted = [replace(e, data=e.data | {"session_id": session, "prepared": True, "after": None}) if e.type == "message" else e for e in d.owed]
            d.owed = [self._message(d.gen + 1, session, first, "brief", fresh=True), *retargeted]

        self._transition(view, key[2], assign)
        self.leases.pop(key, None)
        self._publish("session_started", key, session, role=ROLES[key[2]][0])

    def _owed_message(self, key: Key, effect_id: str) -> tuple[PlanView, OwedEffect] | None:
        view = self._view(*key[:2])
        target = self._target(view, key[2]) if view is not None else None
        owed = next((e for e in target.owed if e.id == effect_id), None) if target is not None else None
        return (view, owed) if owed is not None else None

    def _done_PrepareMessage(self, effect: PrepareMessage, after, error) -> None:
        if error is not None:
            self._message_failed(effect.key, effect.effect_id, effect.session_id, error)
            return
        self._succeeded(effect.id)
        found = self._owed_message(effect.key, effect.effect_id)
        if found is not None:
            view, owed = found
            prepared = replace(owed, data=owed.data | {"after": after, "prepared": True})
            self._bookkeeping(view, effect.key[2], lambda d: setattr(d, "owed", [prepared if e.id == owed.id else e for e in d.owed]))

    def _done_SendMessage(self, effect: SendMessage, result, error) -> None:
        out, key = effect.out, effect.key
        if error is not None:
            self._message_failed(key, out.stable_id, out.session_id, error)
            return
        if result is Delivery.PENDING:
            self._retry_later(effect.id, f"Delivering message {out.stable_id} to {out.session_id} (still pending)", "pending")
            return
        self._succeeded(effect.id)
        found = self._owed_message(key, out.stable_id)
        if found is None:
            return
        view, owed = found
        if isinstance(result, Outgoing):  # absorbed after an interrupt: the same message under a fresh stable id
            renewed = OwedEffect("message", result.stable_id, owed.gen, owed.data | {"after": result.after, "prepared": True})
            self.executors.fresh.add(renewed.id)
            self._bookkeeping(view, key[2], lambda d: setattr(d, "owed", [renewed if e.id == owed.id else e for e in d.owed]))
            return

        def delivered(d: Document | Card) -> None:
            d.owed = [e for e in d.owed if e.id != owed.id]
            d.last_message = asdict(out) | {name: owed.data[name] for name in ("kind", "attempt") if name in owed.data}
            if owed.data.get("kind") == "brief":
                if isinstance(d, Card):
                    if out.session_id not in d.briefed_sessions:  # a resent brief
                        d.briefed_sessions = [*d.briefed_sessions, out.session_id]
                else:
                    d.briefed_session = out.session_id
            if owed.data.get("kind") != "reprompt":
                d.reprompts = 0

        self._bookkeeping(view, key[2], delivered)
        self.sent[out.stable_id] = self.clock()

    def _message_failed(self, key: Key, effect_id: str, session: str, error: BaseException) -> None:
        if isinstance(error, OmnigentAPIError) and error.status == 404:
            self._succeeded(effect_id)
            view = self._view(*key[:2])
            target = self._target(view, key[2]) if view is not None else None
            if isinstance(target, Card):
                if current_session(target) == session and target.attention != "blocked":
                    self._card_session_gone(view, target)
            elif target is not None and target.session_id == session and view.label == key[2]:
                self._session_gone(view, key[2], target)
            return
        self._retry_later(effect_id, f"Sending message {effect_id} to session {session}", error)

    def _done_SendEmail(self, effect: SendEmail, result, error) -> None:
        view = self._view(*effect.key[:2])
        if error is None:
            self._succeeded(effect.id)
            if view is not None:
                view.vault.settle_effect(effect.key[2], effect.effect_id)
            return
        backoff = self._retry_later(effect.id, f"The email {effect.notification.subject!r}", error)
        if self._loop.time() - backoff.first_failed >= self.config.email_retry_window:
            log.error("Dropping the email %r: it kept failing for %gs (%s)", effect.notification.subject, self.config.email_retry_window, error)
            self._succeeded(effect.id)
            if view is not None:
                view.vault.settle_effect(effect.key[2], effect.effect_id)
            self._publish("email_dropped", effect.key, subject=effect.notification.subject)

    def _done_Commit(self, effect: Commit, result, error) -> None:
        if error is not None:
            self._retry_later(effect.id, f"The {effect.vault.id} {effect.transition} commit", error)
            return
        self._succeeded(effect.id)
        if effect.vault.path.exists():
            effect.vault.settle_effect(effect.key[2], effect.effect_id)

    def _done_Observe(self, effect: Observe, observation: Observation | None, error) -> None:
        key = effect.key
        if error is not None:
            log.warning("Reading session %s of %s failed; read again at the next tick or hint: %s", effect.session_id, key, error)
            return
        if key[2] not in (SPEC, PLAN):
            self._card_observed(effect, observation)
            return
        view = None if key[:2] in self.rejecting else self._view(*key[:2])
        document = view.document(key[2]) if view is not None and view.label == key[2] else None
        if document is None or document.gen != effect.gen or document.session_id != effect.session_id:
            return  # emitted for an older version of the target
        if observation.gone:
            self._session_gone(view, key[2], document)
            return
        if self._record_questions(view, key[2], document, document.session_id, observation.elicitations):
            return
        watched = self._watched_turn(key[2], document)
        if watched is None or effect.last is None or watched.stable_id != effect.last.stable_id:
            return
        if observation.unrecorded is not None:
            self._unrecorded(view, key[2], document, watched, observation.unrecorded)
        elif observation.turn is not None and key[2] == PLAN:
            self._planner_turn_ended(view, document, observation.turn)
        elif observation.turn is not None:  # the specifier got it: nothing more to watch
            self._bookkeeping(view, SPEC, lambda d: setattr(d, "last_message", None))

    def _record_questions(self, view: PlanView, label: str, document: Document | Card, session: str, elicitations: list[dict]) -> bool:
        """New elicitations of `session` (the target's current one) become questions (each owes an email); recorded
        questions Omnigent no longer has are dropped."""
        key = (view.project, view.number, label)
        live = {e["elicitation_id"]: e for e in elicitations}
        recorded = _pending(document)
        known = {q["elicitation_id"] for q in recorded} | {a.elicitation_id for a in document.held_answers}
        new = [{"session_id": session, "elicitation_id": eid, "params": e.get("params") or {}} for eid, e in live.items() if eid not in known]
        resolved = [q for q in recorded if q["elicitation_id"] not in live]
        if not new and not resolved:
            return False

        def record(d: Document) -> None:
            _set_questions(d, [q for q in _pending(d) if q["elicitation_id"] in live] + new)
            for question in new:
                d.owed += self._email(d.gen + 1, "question", params=question["params"])

        self._transition(view, label, record)
        for question in new:
            self._publish("question_asked", key, session, elicitation_id=question["elicitation_id"])
        for question in resolved:
            self._publish("question_resolved", key, session, elicitation_id=question["elicitation_id"])
        return True

    def _planner_turn_ended(self, view: PlanView, document: Document, turn) -> None:
        """A planner turn ended without a valid plan_submit: re-prompted up to MAX_REPROMPTS times, then blocked."""
        key = (view.project, view.number, PLAN)
        if document.reprompts < MAX_REPROMPTS:
            attempt = document.reprompts + 1
            text = planner_reprompt_message() + f"\n(Re-prompt {attempt} of {MAX_REPROMPTS}.)\n"

            def reprompt(d: Document) -> None:
                d.reprompts = attempt
                d.owed.append(self._message(d.gen + 1, d.session_id, text, "reprompt"))

            self._transition(view, PLAN, reprompt)
            self._publish("planner_reprompted", key, document.session_id, attempt=attempt)
            return
        reason = f"The planner ended {MAX_REPROMPTS + 1} turns without a valid plan_submit"
        if turn.failed:
            reason += f" (the last one failed: {(turn.error or {}).get('code') or 'unknown error'})"
        reason += ". Regenerate with instructions to resume it."
        self._block_plan(view, document, reason)

    def _block_plan(self, view: PlanView, document: Document, reason: str) -> None:
        def block(d: Document) -> None:
            d.attention, d.blocked_reason = "blocked", reason
            d.owed += self._email(d.gen + 1, "plan_blocked", reason=reason)

        self._transition(view, PLAN, block)
        self._publish("plan_blocked", (view.project, view.number, PLAN), document.session_id, reason=reason)

    def _unrecorded(self, view: PlanView, label: str, target: Document | Card, last: Outgoing, unrecorded) -> None:
        """The engine's latest message never made it into its session (SPEC-1-2 "Mensagem não gravada"): once
        `message_grace` passed since its send, it is owed again (same text, fresh stable id, `after` read again), up to
        MAX_RESENDS times; then the card or PLAN is blocked, or the SPEC gets an alert its next chat clears."""
        key, current = (view.project, view.number, label), self.clock()
        if current - self.sent.setdefault(last.stable_id, current) < self.config.message_grace:
            return
        self.sent.pop(last.stable_id, None)
        attempt = (target.last_message or {}).get("attempt", 0) + 1
        if attempt <= MAX_RESENDS:
            kind = (target.last_message or {}).get("kind") or "resend"

            def resend(t: Document | Card) -> None:
                t.last_message = None
                t.owed.append(self._message(t.gen + 1, last.session_id, last.text, kind, attempt=attempt))

            self._transition(view, label, resend)
            log.warning("%s PLAN-%03d %s: Omnigent never recorded message %s; resending it (attempt %d)", *key, last.stable_id, attempt)
            self._publish("message_resent", key, last.session_id, attempt=attempt)
            return
        code = unrecorded.error_code
        reason = f"Omnigent did not record the engine's message after {MAX_RESENDS + 1} sends" + (f" (last error: {code})" if code else "") + "."
        if isinstance(target, Card):
            self._block_card(view, label, reason)
        elif label == PLAN:
            self._block_plan(view, target, reason + " Regenerate with instructions to resume it.")
        else:
            alert = reason + " Send a chat message to resume the specifier."

            def alerted(d: Document) -> None:
                d.last_message, d.alerts = None, [*d.alerts, alert]

            self._transition(view, SPEC, alerted)
            log.error("%s PLAN-%03d SPEC: %s", *key[:2], alert)
            self._publish("spec_alerted", key, last.session_id, reason=alert)

    def _session_gone(self, view: PlanView, label: str, document: Document) -> None:
        """The session no longer exists (deleted or archived): a new one is started (keeping the slot of a working
        one); its questions are dropped, held answers and owed instructions go to the new session as messages."""
        key, old = (view.project, view.number, label), document.session_id
        working = _occupies(document)

        def forget(d: Document) -> None:
            kept = [
                replace(e, data=e.data | {"session_id": None, "prepared": False, "after": None}) if e.type == "message" else e
                for e in d.owed if not (e.type == "message" and e.data.get("kind") == "brief")
            ]
            answers = [self._message(d.gen + 1, None, answer_message(a.question, a.content, a.action), "answer") for a in d.held_answers]
            d.session_id, d.last_message, d.briefed_session, d.held_answers = None, None, None, []
            d.owed = kept + answers
            _set_questions(d, [])

        self._transition(view, label, forget)
        if working:
            self.leases[key] = "replacement"
        self._emit(Archive(old))
        self._publish("session_gone", key, old)

    def _done_DeliverAnswer(self, effect: DeliverAnswer, result: str | None, error) -> None:
        key, answer = effect.key, effect.answer
        if self.leases.get(key) == "answer":
            del self.leases[key]
        if error is not None or result == "pending":
            self._retry_later(effect.id, f"Delivering the answer to {answer.elicitation_id}", error or "still pending")
            return
        self._succeeded(effect.id)
        view = self._view(*key[:2])
        if view is None:
            return
        document = self._target(view, key[2]) if key[2] not in (SPEC, PLAN) or view.label == key[2] else None
        if document is None or getattr(document, "column", None) == "done" or answer.elicitation_id not in {a.elicitation_id for a in document.held_answers}:
            return
        as_message = result == "expired"

        def delivered(d: Document | Card) -> None:
            d.held_answers = [a for a in d.held_answers if a.elicitation_id != answer.elicitation_id]
            if as_message:
                session = current_session(d) if isinstance(d, Card) else d.session_id
                target = session if answer.session_id == session else None
                d.owed.append(self._message(d.gen + 1, target, answer_message(answer.question, answer.content, answer.action), "answer"))

        self._transition(view, key[2], delivered)
        self._publish("answer_delivered", key, answer.session_id, elicitation_id=answer.elicitation_id, as_message=as_message)

    # --- Cards ------------------------------------------------------------------------

    def _card(self, key: Key) -> tuple[PlanView, Card] | None:
        """The card an effect result is for, unless its Plan is being rejected or the file cannot be read."""
        view = None if key[:2] in self.rejecting else self._view(*key[:2])
        card = self._target(view, key[2]) if view is not None else None
        return (view, card) if card is not None else None

    def _card_session_started(self, effect: StartSession, session: str | None, error) -> None:
        """The generator (Executing) or the evaluator (Reviewing) of a card: recorded with its first message owed (and
        the messages waiting for a session after it), in one write. Start failures are retried, then block the card."""
        key, found = effect.key, self._card(effect.key)
        view, card = found if found is not None else (None, None)
        wanted = (
            card is not None and card.gen == effect.gen and card.column in ACTIVE_COLUMNS and card.attention != "blocked"
            and not card.awaiting_slot and current_session(card) is None and not verdict_recorded(card)
            and CARD_AGENTS[rules.role(card)] == effect.agent
        )
        if error is not None:
            backoff = self._retry_later(effect.id, f"Starting the {effect.agent} session of {key}", error)
            if backoff.attempts >= self.config.session_start_attempts:
                self._succeeded(effect.id)
                if wanted:
                    self._block_card(view, card.id, f"The {effect.agent} session could not be started after {backoff.attempts} attempts: {error}")
            return
        self._succeeded(effect.id)
        if not wanted:
            log.info("%s: the session %s started for gen %d is not needed any more; archiving it", key, session, effect.gen)
            self._emit(Archive(session))
            return
        project = self.registry.projects[key[0]]
        role = rules.role(card)

        def assign(c: Card) -> None:
            if role == GENERATOR:
                c.generator_session_id, c.branch = session, card_branch(view.number, c.id)
                brief = generator_message(project, view.vault, c.id, effect.workspace, c)
            else:
                c.evaluator_session_ids = [*c.evaluator_session_ids, session]
                brief = evaluator_message(project, view.vault, c.id, effect.workspace, c.retry_instructions)
                c.retry_instructions = None
            c.last_message = None
            waiting = [
                replace(e, data=e.data | {"session_id": session, "prepared": True, "after": None}) if e.type == "message" and not e.data.get("session_id") else e
                for e in c.owed
            ]
            c.owed = [self._message(c.gen + 1, session, brief, "brief", fresh=True), *waiting]

        self._transition(view, card.id, assign)
        self._publish("session_started", key, session, role=role)

    def _card_observed(self, effect: Observe, observation: Observation) -> None:
        found = self._card(effect.key)
        if found is None:
            return
        view, card = found
        if card.gen != effect.gen or current_session(card) != effect.session_id or card.attention == "blocked":
            return  # emitted for an older version of the card
        if observation.gone:
            self._card_session_gone(view, card)
            return
        if self._record_questions(view, card.id, card, effect.session_id, observation.elicitations):
            return
        watched = self._watched_card_turn(card, effect.session_id)
        if watched is None or effect.last is None or watched.stable_id != effect.last.stable_id:
            return
        if observation.unrecorded is not None:
            self._unrecorded(view, card.id, card, watched, observation.unrecorded)
            return
        if observation.turn is None:
            return
        if card.column == "executing":
            self._generator_turn(view, card, observation)
        else:
            self._evaluator_turn(view, card, observation)

    def _diverged(self, key: Key, role: str, divergences: list[str]) -> None:
        for divergence in divergences:
            log.warning("%s PLAN-%03d %s: %s final JSON diverges from the MCP calls (%s); the final JSON prevails", *key, role, divergence)

    def _generator_turn(self, view: PlanView, card: Card, observation: Observation) -> None:
        """A valid final JSON (the latest one since the engine's message) moves the card to Reviewing."""
        key = (view.project, view.number, card.id)
        valid = [text for text in observation.texts if rules.generator_problem(text) is None]
        if not valid:
            self._not_final(view, card, GENERATOR, observation)
            return
        summary = parse_final_json(valid[-1])["summary"].strip()
        divergences = rules.generator_divergences(card, summary)

        def review(c: Card) -> None:
            rules.record_generator(c, summary)
            c.column, c.review_start, c.reprompts, c.last_message = "reviewing", len(c.evaluator_session_ids), 0, None
            for criterion in c.criteria:  # the new evaluation starts clean
                criterion.result = criterion.evidence = None

        self._transition(view, card.id, review)
        self._diverged(key, GENERATOR, divergences)
        self._publish("card_reviewing", key, card.generator_session_id, divergences=divergences)

    def _evaluator_turn(self, view: PlanView, card: Card, observation: Observation) -> None:
        """The final JSON verdict, applied to the criteria: an approval waits for its merge; a rejection sends the card
        back to its generator (or blocks it), in the same write."""
        key = (view.project, view.number, card.id)
        valid = [text for text in observation.texts if rules.evaluator_problem(text) is None]
        if not valid:
            self._not_final(view, card, EVALUATOR, observation)
            return
        verdict, divergences, blocked = parse_final_json(valid[-1]), [], []

        def apply(c: Card) -> None:
            divergences.extend(rules.record_verdict(c, verdict))
            c.reprompts, c.last_message = 0, None
            if verdict["verdict"] == "rejected":
                failed = [criterion for criterion in c.criteria if criterion.result == "failed"]
                blocked.append(self._back(c, "the evaluator rejected the card", lambda c: rejection_message(c, failed, verdict["summary"])))

        updated = self._transition(view, card.id, apply)
        self._diverged(key, EVALUATOR, divergences)
        self._publish("card_evaluated", key, current_session(card), verdict=verdict["verdict"], divergences=divergences)
        if blocked and blocked[0]:
            self._blocked(key, updated)
        elif blocked:
            self._publish("card_rejected", key, updated.generator_session_id, iteration=updated.iteration)

    def _not_final(self, view: PlanView, card: Card, role: str, observation: Observation) -> None:
        """A turn without a valid final JSON: re-prompted (bounded), then the card is blocked; a chat answer is left alone."""
        key, turn = (view.project, view.number, card.id), observation.turn
        if observation.chatted and not turn.failed:
            log.info("%s PLAN-%03d %s: the %s answered a chat; the card waits", *key, role)
            return
        problem = PROBLEMS[role](observation.texts[-1] if observation.texts else None)
        if turn.failed:
            problem = f"the turn failed ({(turn.error or {}).get('code') or 'unknown error'})"
        if card.reprompts >= MAX_REPROMPTS:
            self._block_card(view, card.id, f"The {role} ended {card.reprompts + 1} turns without the required final JSON: {problem}.")
            return
        attempt, text = card.reprompts + 1, reprompt_message(card.id, role, problem)

        def reprompt(c: Card) -> None:
            c.reprompts = attempt
            c.owed.append(self._message(c.gen + 1, current_session(c), text, "reprompt"))

        self._transition(view, card.id, reprompt)
        self._publish("card_reprompted", key, current_session(card), role=role, attempt=attempt)

    def _back(self, c: Card, reason: str, message: Callable[[Card], str]) -> bool:
        """A cycle ended without approval (in a card mutation): `iteration` + 1 and back to Executing with `message`
        owed to the generator session, or blocked at the cap. Returns whether it blocked."""
        c.iteration = min(c.iteration + 1, MAX_ITERATIONS)
        c.reprompts, c.last_message = 0, None
        if c.iteration < MAX_ITERATIONS:
            c.column, c.review_start = "executing", len(c.evaluator_session_ids)
            c.owed.append(self._message(c.gen + 1, c.generator_session_id, message(c), "instructions"))
            return False
        self._block_fields(c, f"{MAX_ITERATIONS} iterations without approval; in the last one {reason}.")
        return True

    def _block_fields(self, c: Card, reason: str) -> None:
        """Blocked (in a card mutation): the reason in the log, no more messages, and the interrupt of its session, the
        commit and the email owed."""
        session = current_session(c)
        c.attention, c.reprompts = "blocked", 0
        c.log.append(LogEntry(c.iteration, "blocked", reason.strip()))
        c.owed = [e for e in c.owed if e.type != "message"]
        if session and session not in interrupted(c):
            c.owed.append(_owe("interrupt", c.gen + 1, session_id=session))
        if self.registry.versioning:
            c.owed.append(_owe("commit", c.gen + 1, transition="card_blocked"))
        c.owed += self._email(c.gen + 1, "card_blocked", reason=reason.strip())

    def _block_card(self, view: PlanView, card_id: str, reason: str) -> Card:
        card = self._transition(view, card_id, lambda c: self._block_fields(c, reason))
        self._blocked((view.project, view.number, card_id), card)
        return card

    def _blocked(self, key: Key, card: Card) -> None:
        for effect_id in (f"start:{'/'.join(map(str, key))}", f"merge:{'/'.join(map(str, key))}"):
            self._succeeded(effect_id)
        self.clocks.pop(key, None)
        reason = card.log[-1].text
        log.warning("%s PLAN-%03d %s blocked: %s", *key, reason)
        self._publish("card_blocked", key, current_session(card), reason=reason)

    def _card_session_gone(self, view: PlanView, card: Card) -> None:
        """The card's session no longer exists: a new one replaces it (the card keeps its slot). Its questions are
        dropped; held answers and owed messages go to the new session as messages."""
        old, key = current_session(card), (view.project, view.number, card.id)

        def forget(c: Card) -> None:
            if c.column == "executing":
                c.generator_session_id = None
            else:
                c.review_start = len(c.evaluator_session_ids)
            kept = [
                replace(e, data=e.data | {"session_id": None, "prepared": False, "after": None}) if e.type == "message" else e
                for e in c.owed if not (e.type == "message" and e.data.get("kind") == "brief")
            ]
            answers = [self._message(c.gen + 1, None, answer_message(a.question, a.content, a.action), "answer") for a in c.held_answers]
            c.last_message, c.held_answers, c.owed = None, [], kept + answers
            _set_questions(c, [])

        self._transition(view, card.id, forget)
        self._emit(Archive(old))
        self._publish("session_gone", key, old)

    def _done_Merge(self, effect: Merge, result, error) -> None:
        """Merged: Done, with its commit and email owed (and the Plan's publish once every card is Done). A conflict
        sends the card back with the rebase instruction; a merge that keeps failing blocks it."""
        key, found = effect.key, self._card(effect.key)
        view, card = found if found is not None else (None, None)
        if card is None or card.gen != effect.gen or card.attention == "blocked" or not verdict_recorded(card) or card.log[-1].verdict != "approved":
            self._succeeded(effect.id)
            return
        if error is not None:
            backoff = self._retry_later(effect.id, f"Merging {key}", error)
            if backoff.attempts >= self.config.session_start_attempts:
                self._block_card(view, card.id, f"Merging the card into the Plan branch failed {backoff.attempts} times: {error}")
            return
        self._succeeded(effect.id)
        if not result.merged:
            conflicts, blocked = result.conflicts, []
            reason = f"merging the card into the Plan branch conflicted in {', '.join(conflicts)}"
            updated = self._transition(view, card.id, lambda c: blocked.append(self._back(c, reason, lambda c: rebase_message(view.vault, c, conflicts))))
            if blocked[0]:
                self._blocked(key, updated)
            else:
                self._publish("card_merge_conflict", key, updated.generator_session_id, iteration=updated.iteration, conflicts=list(conflicts))
            return
        others = view.vault.list_cards(strict=False)
        complete = len(others) == len(list(view.vault.cards_dir.glob("CARD-*.md"))) and all(c.column == "done" for c in others if c.id != card.id)

        def done(c: Card) -> None:
            c.column, c.last_message = "done", None
            if self.registry.versioning:
                c.owed.append(_owe("commit", c.gen + 1, transition="card_done"))
            c.owed += self._email(c.gen + 1, "card_done")
            if complete:
                c.owed.append(_owe("publish", c.gen + 1))

        self._transition(view, card.id, done)
        self._publish("card_done", key, commit=result.commit)

    def _done_Interrupt(self, effect: Interrupt, settled, error) -> None:
        """Confirmed: the slot is free and the messages still owed to the session are renewed (Omnigent absorbs a resend
        of one the interrupt cancelled). Unconfirmed after the attempts: the session is orphaned, with an alert."""
        key, found = effect.key, self._card(effect.key)
        if found is None:
            self._succeeded(effect.id)
            return
        view, _ = found
        session = effect.session_id
        if error is not None or not settled:
            backoff = self._retry_later(effect.id, f"Interrupting session {session} of {key}", error or "not stopped yet")
            if backoff.attempts < self.config.session_start_attempts:
                return
            self._succeeded(effect.id)
            alert = f"Session {session} was not confirmed stopped after {backoff.attempts} interrupt attempts; it is orphaned and no longer holds an agent slot."

            def orphan(c: Card) -> None:
                c.owed = [e for e in c.owed if e.id != effect.effect_id]
                c.alerts = [*c.alerts, alert]

            self._bookkeeping(view, key[2], orphan)
            log.error("%s PLAN-%03d %s: %s", *key, alert)
            self._publish("session_orphaned", key, session, reason=alert)
            return
        self._succeeded(effect.id)

        def stopped(c: Card) -> None:
            owed = []
            for e in c.owed:
                if e.id == effect.effect_id:
                    continue
                if e.type == "message" and e.data.get("session_id") == session:
                    e = replace(e, id=new_stable_id(), data=e.data | {"prepared": False, "after": None})
                    self.executors.fresh.add(e.id)
                owed.append(e)
            c.owed = owed

        self._bookkeeping(view, key[2], stopped)
        self._publish("session_interrupted", key, session)

    def _done_Publish(self, effect: Publish, result: Published | bool | None, error) -> None:
        key = effect.key
        if error is not None:
            self._retry_later(effect.id, f"Publishing {key[0]} PLAN-{key[1]:03d}", error)
            self._publish("plan_publish_failed", key[:2], error=str(error))
            return
        self._succeeded(effect.id)
        if not effect.vault.path.exists():
            return
        if result is True:
            self._publish("plan_pushed", key[:2])  # the later commits reached the PR (Merge no longer waits for them)
        elif result is not None and self.registry.pr_states.record_publication(effect.vault, result.revision, result.url, result.previous):
            if result.previous is not None:
                self._publish(f"pull_request_{result.previous}", key[:2])
            self._publish("pull_request_recorded", key[:2], revision=result.revision, url=result.url)
            if result.opened:
                self._publish("plan_published", key[:2], url=result.url)
            else:
                self._publish("plan_pushed", key[:2])
        if effect.effect_id:
            effect.vault.settle_effect(key[2], effect.effect_id)

    def _done_MergePullRequest(self, effect: MergePullRequest, result, error) -> None:
        """Record the result on the latest record of the merged PR (a refusal is appended and keeps it `open`), then reply."""
        if error is None and result is None:
            error = EngineError(UNPUSHED)
        if error is not None:
            if not effect.reply.done():
                effect.reply.set_exception(error)
            return
        vault, refusal = self.registry.plan_vault(*effect.plan), None
        if result.refusal is not None:
            refusal = self.registry.pr_states.record_refusal(vault, effect.url, result.refusal)
            self._publish("pull_request_refused", effect.plan, reason=refusal["reason"])
        elif self.registry.pr_states.record_state(vault, effect.url, result.state):
            self._publish(f"pull_request_{result.state}", effect.plan)
        if not effect.reply.done():
            effect.reply.set_result({"state": "refused" if refusal else result.state, "refusal": refusal})

    def _done_Archive(self, effect: Archive, result, error) -> None:
        if error is not None:
            log.warning("Archiving session %s failed: %s", effect.session_id, error)

    def _done_RejectPlan(self, effect: RejectPlan, sessions, error) -> None:
        if error is not None:
            self._retry_later(effect.id, f"Rejecting {effect.plan[0]} PLAN-{effect.plan[1]:03d}", error)
            return
        self._succeeded(effect.id)
        self.registry.pr_states.forget(*effect.plan)
        self.rejecting.discard(effect.plan)
        for key in [k for k in self.leases if k[:2] == effect.plan]:
            del self.leases[key]
        for key in [k for k in self.clocks if k[:2] == effect.plan]:
            del self.clocks[key]
        self._publish("plan_rejected", effect.plan, sessions=sessions)

    def _done_Chat(self, effect: Chat, session, error) -> None:
        if effect.reply.done():
            return
        if error is not None:
            effect.reply.set_exception(error)
            return
        effect.reply.set_result(session)
        view = self._view(*effect.key[:2]) if effect.key is not None and effect.key[2] == SPEC else None
        if view is not None and view.spec.alerts:  # the user's chat resumes the specifier
            self._bookkeeping(view, SPEC, lambda d: setattr(d, "alerts", []))

