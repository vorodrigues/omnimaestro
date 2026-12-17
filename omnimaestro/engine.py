"""Deterministic engine (no LLM): Plans from Specification to Planning, and cards from Backlog to Done.

Cards are addressed as "SPEC", "PLAN" or "CARD-<kk>". Every write goes through the vault layer and every
state change is published on the EventBus. Kinds: plan_created, specifier_restarted, spec_approved,
planning_started, plan_approved, regenerated, plan_rejected, question_asked, question_answered,
question_resolved; card_dispatched, card_assigned (a new generator/evaluator session, `role`), card_reviewing,
card_rejected, card_merge_conflict, card_done, card_blocked (`reason`), card_retried, plan_published (`url`)
and plan_publish_failed (`error`, `attempt`).

Active agent sessions (the `max_concurrent_agents` budget) are the sessions Omnimaestro is waiting on,
derived from the files: the generator of each card in Executing and the evaluator of each card in Reviewing
(also while that session is still being started), the specifier of each Plan whose SPEC is
`under_development` and the planner of each Plan whose PLAN is `under_development` (or not written yet).
Blocked cards and documents under review or approved do not count. The limit gates what the engine starts
on its own (Backlog -> Executing); sessions started by a user action (new Plan, SPEC approval, Retry)
start at once and take their slot from the next dispatches.

`iteration` counts the Executing -> Reviewing cycles that ended without approval (a rejection or a merge
conflict); the third one blocks the card.

Only the current agent output moves a card, also across restarts: the current review's evaluator is the one
appended since the card entered Reviewing (`Card.review_start`), a review whose verdict is in the log is
over, and a generator final JSON counts only once the instructions owed to its session
(`Card.pending_message`) were delivered and only if it is still the session's latest message. A recorded
session without any message yet (stopped before its first one) still gets its full first message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

from omnimaestro import agents
from omnimaestro.agent_context import evaluator_message, generator_message, planner_message, rebase_message, rejection_message, retry_message, specifier_message
from omnimaestro.agents import OmnigentSetup
from omnimaestro.config import Config
from omnimaestro.events import Event, EventBus
from omnimaestro.gitops import GitError, card_branch
from omnimaestro.mcp_server import EVALUATOR as EVALUATOR_ROLE
from omnimaestro.mcp_server import GENERATOR as GENERATOR_ROLE
from omnimaestro.mcp_server import Owner
from omnimaestro.notifications import Notifier
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import OmnigentAPIError, OmnigentClient, last_assistant_text
from omnimaestro.projects import Project
from omnimaestro.registry import Registry
from omnimaestro.vault import _LOCK as VAULT_LOCK
from omnimaestro.vault import MAX_ITERATIONS, RESULTS, VERDICTS, Card, Document, LogEntry, PlanVault, allocate_plan_number, slugify
from omnimaestro.watcher import SessionWatcher

log = logging.getLogger(__name__)

SPEC, PLAN = "SPEC", "PLAN"
ACTIONS = ("accept", "decline", "cancel")
ACTIVE_COLUMNS = ("executing", "reviewing")
RUNNER_TIMEOUT, RUNNER_POLL = 30.0, 0.5  # relaunch of an offline runner
FENCE_RE = re.compile(r"```(?:json)?[ \t]*\n(.*?)```", re.DOTALL)

CardKey = tuple[str, int, str]  # (Project, Plan number, card id)


class EngineError(Exception):
    """Action refused by the engine rules; nothing was changed."""


class SessionStartError(OmnigentError):
    """An agent session could not be started, retries with backoff included."""


def parse_final_json(text: str | None) -> dict | None:
    """The JSON object ending an agent turn: the whole text, else the last ```json fenced block, else the outermost {...}."""
    if not text:
        return None
    candidates = [text.strip(), *reversed(FENCE_RE.findall(text))]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _generator_summary(final: dict | None) -> str | None:
    """`summary` of a valid generator final JSON `{status: "completed", summary}`."""
    if final and final.get("status") == "completed" and isinstance(final.get("summary"), str) and final["summary"].strip():
        return final["summary"].strip()
    return None


def _evaluator_verdict(final: dict | None) -> dict | None:
    """A valid evaluator final JSON `{verdict, criteria: [{id, result, evidence}], summary}`."""
    if not final or final.get("verdict") not in VERDICTS or not isinstance(final.get("summary"), str) or not isinstance(final.get("criteria"), list):
        return None
    valid = all(
        isinstance(c, dict) and isinstance(c.get("id"), str) and c.get("result") in RESULTS and isinstance(c.get("evidence"), str) for c in final["criteria"]
    )
    return final if valid else None


def _final_message(snapshot: dict) -> tuple[str, str] | None:
    """(item key, text) of the agent message that ended the turn: idle, nothing queued, the last message is the agent's."""
    if snapshot.get("status") != "idle" or snapshot.get("pending_inputs"):
        return None
    items = snapshot.get("items") or []
    for n in range(len(items) - 1, -1, -1):
        if items[n].get("type") == "message":
            text = last_assistant_text([items[n]]) if items[n].get("role") == "assistant" else None
            return (items[n].get("id") or str(n), text) if text else None
    return None


def _pr_body(vault: PlanVault, spec: Document, cards: list[Card]) -> str:
    """Plan title, the first paragraph of the SPEC and the list of cards."""
    summary = next((block.strip() for block in spec.body.split("\n\n") if block.strip() and not block.lstrip().startswith(("#", "---"))), "")
    lines = [f"# {vault.id}: {spec.title or vault.slug}", ""] + ([summary, ""] if summary else [])
    lines += ["## Cards", "", *(f"- {card.id}: {card.title}" for card in cards), ""]
    lines.append("Opened by Omnimaestro: every card was approved by its evaluator and merged into this branch.")
    return "\n".join(lines) + "\n"


def _briefed(snapshot: dict) -> bool:
    """The session got its first message: it has a message item or a queued input."""
    return bool(snapshot.get("pending_inputs")) or any(item.get("type") == "message" for item in snapshot.get("items") or [])


def _verdict_recorded(card: Card) -> bool:
    """The current review is over: its evaluator verdict is the latest entry of the iteration log."""
    return bool(card.log) and card.log[-1].kind == "evaluator"


def _set(**fields) -> Callable[[Card], None]:
    def mutate(card: Card) -> None:
        for name, value in fields.items():
            setattr(card, name, value)

    return mutate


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
        config: Config,
        *,
        reconnect_delay: float = 1.0,
    ):
        self.registry = registry
        self.events = events
        self.notifier = notifier
        self.client = client
        self.setup = setup
        self.owners = owners
        self.config = config
        self.watcher = SessionWatcher(
            client, on_elicitation=self._on_elicitation, on_resolved=self._on_resolved, on_turn_end=self._on_turn_end, reconnect_delay=reconnect_delay,
        )
        self._dispatch_lock = asyncio.Lock()  # the single authority over Backlog -> Executing
        self._locks: dict[CardKey, asyncio.Lock] = {}  # serializes the transitions of each card
        self._starting: set[tuple] = set()  # cards/Plans whose session start is in flight (no double start)
        self._timers: dict[CardKey, asyncio.Task] = {}  # stage timeout of each active card
        self._jobs: set[asyncio.Task] = set()
        self._handled: dict[str, str] = {}  # session -> last final message applied (or found stale)
        self._inflight: set[tuple[str, str]] = set()  # (session, final message) being applied

    async def start(self) -> None:
        """Startup reconciliation (idempotent; the index was rebuilt from the files by the app).

        Watch the live sessions again, restart a missing specifier/planner, redispatch each card in Executing or
        Reviewing without a live session, then dispatch the Backlog. A live session's first snapshot reports
        the turn end that may have been missed while Omnimaestro was down.
        """
        for plan in self.registry.index.plans():
            await self._reconcile_plan(plan)
        cards = self.registry.index.cards()
        for row in cards:
            if row["column"] in ACTIVE_COLUMNS and row["attention"] != "blocked":
                await self._reconcile_card(row)
        await self._settle_owed(cards)
        self._publish_done_plans(cards)
        await self.dispatch()
        self._spawn(self._tick_loop())

    async def _settle_owed(self, cards: list[dict]) -> None:
        """Deliver the effects a Done/blocked transition still owes (cut short by a stop or a failed commit)."""
        for row in cards:
            key = (row["project"], row["plan_number"], row["id"])
            if (row["column"] != "done" and row["attention"] != "blocked") or self._lock(key).locked():
                continue
            async with self._lock(key):
                card = await asyncio.to_thread(self.registry.plan_vault(key[0], key[1]).read_card, key[2])
                if card.pending_effect:
                    try:
                        await self._settle(key, card)
                    except GitError as error:
                        log.warning("%s PLAN-%03d %s: owed %s effects not delivered yet, retried at the next tick: %s", *key, card.pending_effect, error)

    def _publish_done_plans(self, cards: list[dict]) -> None:
        """Publish each execution Plan whose cards are all Done (a Plan with `PR.md` returns at once)."""
        for plan in self.registry.index.plans():
            own = [c for c in cards if (c["project"], c["plan_number"]) == (plan["project"], plan["number"])]
            if plan["stage"] == "execution" and own and all(c["column"] == "done" for c in own):
                self._start_once((plan["project"], plan["number"], "PR"), partial(self._publish_plan, plan["project"], plan["number"]))

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.tick_interval)
            try:
                await self._tick()
            except Exception:
                log.exception("Engine tick failed")

    async def _tick(self) -> None:
        """Dispatch what fits (a slot may have freed anywhere, e.g. a submitted SPEC or PLAN), reconcile each idle
        active card again (owed message, gone session, unwatched session), re-check its current session for a final
        message not applied yet (e.g. after an Omnigent error) and publish the complete Plans still without a PR."""
        await self.dispatch()
        cards = self.registry.index.cards()
        await self._settle_owed(cards)
        self._publish_done_plans(cards)
        for row in cards:
            key = (row["project"], row["plan_number"], row["id"])
            if row["column"] not in ACTIVE_COLUMNS or row["attention"] == "blocked" or key in self._starting or self._lock(key).locked():
                continue
            await self._reconcile_card(row, attempt=self.config.session_start_attempts)  # no extra re-check chain
            if key in self._starting:  # being redispatched
                continue
            card = await asyncio.to_thread(self.registry.plan_vault(key[0], key[1]).read_card, key[2])
            if card.column == "executing" and not card.pending_message:
                session = card.generator_session_id
            elif card.column == "reviewing" and not _verdict_recorded(card):
                session = card.current_evaluator
            else:
                continue
            if session:
                try:
                    await self._on_turn_end(session)
                except OmnigentError as error:
                    log.warning("%s PLAN-%03d %s: re-checking session %s failed: %s", *key, session, error)

    async def close(self) -> None:
        tasks = [*self._timers.values(), *self._jobs]
        self._timers.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.watcher.close()

    # --- Helpers ----------------------------------------------------------------

    def _project(self, name: str) -> Project:
        if name not in self.registry.projects:
            raise EngineError(f"Unknown Project {name!r}")
        return self.registry.projects[name]

    def _publish(self, kind: str, project: str, plan: int, card: str | None, session: str | None = None, **data) -> None:
        self.events.publish(Event(kind, project, plan, card, session, data))

    async def _start_session(self, project: str, agent: str, workspace: Path, title: str) -> str:
        """The single place where agent sessions are created, retried with exponential backoff (Symphony)."""
        attempts = self.config.session_start_attempts
        for attempt in range(1, attempts + 1):
            try:
                if project not in self.setup.project_ids:
                    self.setup.project_ids[project] = await self.client.ensure_project(project)
                session = await self.client.create_session(
                    agent_id=self.setup.agent_ids[agent], project_id=self.setup.project_ids[project], host_id=self.setup.host_id, workspace=workspace, title=title,
                )
                return session["id"]
            except OmnigentError as error:
                if attempt == attempts:
                    raise SessionStartError(f"The {agent} session could not be started after {attempts} attempts: {error}") from error
                delay = self._backoff(attempt)
                log.warning("Starting the %s session %r failed (attempt %d of %d), retrying in %gs: %s", agent, title, attempt, attempts, delay, error)
                await asyncio.sleep(delay)

    def _backoff(self, attempt: int) -> float:
        """Delay after the failed `attempt` (Symphony): min(base * factor ** (attempt - 1), max)."""
        config = self.config
        return min(config.session_start_base_delay * config.session_start_backoff_factor ** (attempt - 1), config.session_start_max_delay)

    async def _retrying(self, what: str, call: Callable[[], Awaitable]):
        """`call()`, retried on Omnigent errors with the session-start backoff; the last error is raised."""
        attempts = self.config.session_start_attempts
        for attempt in range(1, attempts + 1):
            try:
                return await call()
            except OmnigentError as error:
                if attempt == attempts:
                    raise
                delay = self._backoff(attempt)
                log.warning("%s failed (attempt %d of %d), retrying in %gs: %s", what, attempt, attempts, delay, error)
                await asyncio.sleep(delay)

    def _spawn(self, coro: Awaitable) -> None:
        task = asyncio.create_task(coro)
        self._jobs.add(task)
        task.add_done_callback(self._job_done)

    def _job_done(self, task: asyncio.Task) -> None:
        self._jobs.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("Engine job %s failed", task.get_name(), exc_info=task.exception())

    def _start_once(self, key: tuple, job: Callable[[], Awaitable]) -> None:
        """Run `job` in the background unless a start for `key` is already in flight."""
        if key in self._starting:
            return
        self._starting.add(key)

        async def run() -> None:
            try:
                await job()
            finally:
                self._starting.discard(key)

        self._spawn(run())

    async def _live(self, session: str, workspace: Path) -> dict | None:
        """Snapshot (with items) of the session if it exists, is not archived and has (or got, relaunched) an online runner."""
        try:
            snapshot = await self.client.get_session(session)
        except OmnigentAPIError as error:
            if error.status == 404:
                return None
            raise
        if snapshot.get("archived") or (snapshot.get("runner_online") is False and not await self._relaunch(session, workspace)):
            return None
        return snapshot

    async def _relaunch(self, session: str, workspace: Path) -> bool:
        if not workspace.is_dir():
            return False
        try:
            runner = (await self.client.launch_runner(self.setup.host_id, session, workspace))["runner_id"]
            for _ in range(int(RUNNER_TIMEOUT / RUNNER_POLL)):
                status = await self.client.runner_status(runner)
                if status.get("online") is True or status.get("status") == "online":
                    log.info("Relaunched the offline runner of session %s", session)
                    return True
                await asyncio.sleep(RUNNER_POLL)
        except OmnigentAPIError as error:
            if error.status >= 500:
                raise  # transient: the caller checks again
            log.warning("Relaunching the runner of session %s failed: %s", session, error)
        return False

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
            vault.create(title=title, description=description)
            return vault, worktree

        vault, worktree = await asyncio.to_thread(prepare)
        session = await self._start_specifier(project, vault, worktree, title, description)
        self._publish("plan_created", project, vault.number, SPEC, session, title=title)
        return vault

    async def _start_specifier(self, project: str, vault: PlanVault, worktree: Path, title: str, description: str) -> str:
        session = await self._start_session(project, agents.SPECIFIER, worktree, f"{project} {vault.id} SPEC: {title}")
        # Written before the first message: the agent's MCP calls are authorized from the files.
        await asyncio.to_thread(vault.write_spec, session_id=session)
        self.watcher.watch(session)
        message = specifier_message(self._project(project), vault, worktree, title, description)
        await self._retrying(f"Briefing specifier {session}", partial(self.client.send_message, session, message))
        return session

    async def _start_planning(self, project: str, vault: PlanVault, title: str) -> str:
        worktree = self.registry.gits[project].plan_worktree(vault.number)
        session = await self._start_session(project, agents.PLANNER, worktree, f"{project} {vault.id} PLAN: {title}")
        await asyncio.to_thread(vault.write_plan, session_id=session)  # PLAN.md `under_development`, owned by the planner
        self.watcher.watch(session)
        message = await asyncio.to_thread(planner_message, self._project(project), vault, worktree)
        await self._retrying(f"Briefing planner {session}", partial(self.client.send_message, session, message))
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
            await self.dispatch()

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
        try:
            await self._retrying(f"Sending instructions to {session}", partial(self.client.send_message, session, instructions))
        except OmnigentError:
            # Not delivered: back under review, so the user can Approve or Regenerate again.
            await asyncio.to_thread(vault.write_spec if card == SPEC else vault.write_plan, status="under_review")
            raise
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
        for key in [key for key in self._timers if key[:2] == (project, number)]:
            self._disarm(key)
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
        await self.dispatch()  # its active sessions freed their slots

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
            return target.current_evaluator if target.column == "reviewing" else target.generator_session_id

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

    # --- Startup reconciliation -------------------------------------------------

    async def _reconcile_plan(self, plan: dict) -> None:
        project, number = plan["project"], plan["number"]
        if plan["stage"] == "specification":
            session, label, restart = plan["spec_session_id"], SPEC, self._restart_specifier
            active = plan["spec_status"] == "under_development"
        elif plan["stage"] == "planning":
            session, label, restart = plan["plan_session_id"], PLAN, self._restart_planner
            active = plan["plan_status"] in (None, "under_development")
        else:
            return
        if not session:
            log.info("%s PLAN-%03d %s has no agent session; starting it", project, number, label)
            self._start_once((project, number, label), partial(restart, project, number))
            return
        self.watcher.watch(session)
        if active:  # the agent is working on the document: it must have its first message, and exist
            self._start_once((project, number, label), partial(self._brief_document_session, project, number, label, session))

    async def _brief_document_session(self, project: str, number: int, label: str, session: str) -> None:
        """A specifier/planner stopped before its first message gets it; a gone one is restarted."""
        vault, worktree = self.registry.plan_vault(project, number), self.registry.gits[project].plan_worktree(number)
        snapshot = await self._retrying(f"Checking session {session}", partial(self._live, session, worktree))
        if snapshot is None:
            log.info("%s PLAN-%03d %s: session %s is gone; starting a new one", project, number, label, session)
            await (self._restart_specifier if label == SPEC else self._restart_planner)(project, number)
        elif not _briefed(snapshot):
            log.info("%s PLAN-%03d %s: session %s never got its first message; sending it", project, number, label, session)
            spec = await asyncio.to_thread(vault.read_spec)
            title = spec.title or vault.slug
            message = (
                specifier_message(self._project(project), vault, worktree, title, spec.description or title)
                if label == SPEC else await asyncio.to_thread(planner_message, self._project(project), vault, worktree)
            )
            await self._retrying(f"Briefing session {session}", partial(self.client.send_message, session, message))

    async def _restart_specifier(self, project: str, number: int) -> None:
        vault = self.registry.plan_vault(project, number)
        spec = await asyncio.to_thread(vault.read_spec)
        worktree = await asyncio.to_thread(self.registry.gits[project].create_plan_worktree, number)
        title = spec.title or vault.slug
        session = await self._start_specifier(project, vault, worktree, title, spec.description or title)
        self._publish("specifier_restarted", project, number, SPEC, session)

    async def _restart_planner(self, project: str, number: int) -> None:
        vault = self.registry.plan_vault(project, number)
        spec = await asyncio.to_thread(vault.read_spec)
        await self._start_planning(project, vault, spec.title or vault.slug)

    async def _reconcile_card(self, row: dict, attempt: int = 1) -> None:
        key = (row["project"], row["plan_number"], row["id"])
        if key in self._starting:
            return
        card = await asyncio.to_thread(self.registry.plan_vault(key[0], key[1]).read_card, key[2])
        column = card.column
        if column == "reviewing" and _verdict_recorded(card):  # approved; stopped before the merge
            self._start_once(key, partial(self._card_job, key, partial(self._merge, key)))
            return
        # A review without its evaluator gets a new one, never the previous one; owed messages are (re)sent.
        executing = column == "executing"
        session = card.generator_session_id if executing else card.current_evaluator
        role = GENERATOR_ROLE if executing else EVALUATOR_ROLE
        workspace = self.registry.gits[key[0]].card_worktree(key[1], key[2])
        try:
            snapshot = session and await self._live(session, workspace)
        except OmnigentError as error:
            # Keep the card protected (watched, timed) and check again later.
            delay = self._backoff(attempt)
            log.warning("%s PLAN-%03d %s: checking session %s failed, checking again in %gs: %s", *key, session, delay, error)
            self.watcher.watch(session)
            if key not in self._timers:
                self._arm(key, column)
            if attempt < self.config.session_start_attempts:  # then the tick keeps reconciling
                self._spawn(self._reconcile_later(row, attempt + 1, delay))
            return
        if snapshot and _briefed(snapshot) and not (executing and card.pending_message):
            self.watcher.watch(session)
            if key not in self._timers:
                self._arm(key, column)
            return
        if snapshot:
            log.info("%s PLAN-%03d %s has a message its %s session never received; delivering it", *key, role)
        else:
            log.info("%s PLAN-%03d %s is in %s without a live session; redispatching it", *key, column)
        work = self._send_generator if column == "executing" else self._start_evaluator
        self._start_once(key, partial(self._card_job, key, partial(work, key)))

    async def _reconcile_later(self, row: dict, attempt: int, delay: float) -> None:
        await asyncio.sleep(delay)
        await self._reconcile_card(row, attempt)

    # --- Dispatch (Backlog -> Executing) ----------------------------------------

    def active_sessions(self) -> int:
        """Agent sessions Omnimaestro is waiting on (see the module docstring), from the index."""
        count = sum(
            1
            for p in self.registry.index.plans()
            if (p["stage"] == "specification" and p["spec_status"] == "under_development")
            or (p["stage"] == "planning" and p["plan_status"] in (None, "under_development"))
        )
        return count + sum(1 for c in self.registry.index.cards() if c["column"] in ACTIVE_COLUMNS and c["attention"] != "blocked")

    def _queue(self) -> list[dict]:
        """Backlog cards whose dependencies are all Done: oldest Plan first (PLAN approval time), then card number."""
        plans = {(p["project"], p["number"]): p for p in self.registry.index.plans() if p["stage"] == "execution"}
        cards = self.registry.index.cards()
        done = {(c["project"], c["plan_number"], c["id"]) for c in cards if c["column"] == "done"}
        eligible = [
            c for c in cards
            if c["column"] == "backlog" and (c["project"], c["plan_number"]) in plans
            and all((c["project"], c["plan_number"], dependency) in done for dependency in c["depends_on"])
        ]
        return sorted(eligible, key=lambda c: (plans[(c["project"], c["plan_number"])]["plan_updated_at"], c["project"], c["plan_number"], c["id"]))

    async def dispatch(self) -> list[CardKey]:
        """Move the eligible Backlog cards to Executing, in queue order while slots remain, and start their generators.

        Serialized, and the column is written before the generator starts: no card is dispatched twice and the
        limit holds across concurrent calls. Called on PLAN approval, at startup and when a card leaves the
        active stages (Done or blocked). Returns the dispatched cards.
        """
        async with self._dispatch_lock:
            slots = self.config.max_concurrent_agents - self.active_sessions()
            dispatched = []
            for row in self._queue():
                if slots <= 0:
                    break
                key = (row["project"], row["plan_number"], row["id"])
                vault = self.registry.plan_vault(key[0], key[1])
                await asyncio.to_thread(vault.update_card, key[2], _set(column="executing"))
                slots -= 1
                dispatched.append(key)
                self._publish("card_dispatched", *key)
                self._start_once(key, partial(self._card_job, key, partial(self._send_generator, key)))
            return dispatched

    # --- Card transitions (each under the card lock) ----------------------------

    def _lock(self, key: CardKey) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def _card_job(self, key: CardKey, work: Callable[[], Awaitable]) -> None:
        async with self._lock(key):
            await self._guard(key, work)

    async def _guard(self, key: CardKey, work: Callable[[], Awaitable]) -> None:
        """Run a transition (card lock held); an agent or git failure that survives the retries blocks the card."""
        try:
            await work()
        except (OmnigentError, GitError) as error:
            await self._block(key, str(error))

    async def _send_generator(self, key: CardKey) -> None:
        """Deliver the card's `pending_message` to its generator session (then clear it). A session that never got
        its first message gets the full context first; without a live session, a new one is started."""
        project, number, card_id = key
        vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
        worktree = await asyncio.to_thread(git.create_card_worktree, number, card_id)
        card = await asyncio.to_thread(vault.read_card, card_id)
        session, text = card.generator_session_id, card.pending_message
        snapshot = session and await self._retrying(f"Checking session {session}", partial(self._live, session, worktree))
        if not snapshot:
            session = await self._start_session(project, agents.GENERATOR, worktree, f"{project} {vault.id} {card_id}: {card.title}")
            # Written before the first message: the agent's MCP calls are authorized from the files.
            await asyncio.to_thread(vault.update_card, card_id, _set(generator_session_id=session, branch=card_branch(number, card_id)))
            snapshot = {}
        self.watcher.watch(session)
        if not _briefed(snapshot):
            first = await asyncio.to_thread(generator_message, self._project(project), vault, card_id, worktree)
            await self._retrying(f"Briefing generator {session}", partial(self.client.send_message, session, first + (f"\n{text}" if text else "")))
            self._publish("card_assigned", project, number, card_id, session, role=GENERATOR_ROLE)
        elif text:
            await self._retrying(f"Sending instructions to generator {session}", partial(self.client.send_message, session, text))
        if text:
            await asyncio.to_thread(vault.update_card, card_id, _set(pending_message=None))
        self._arm(key, "executing")

    async def _start_evaluator(self, key: CardKey) -> None:
        """Brief the current review's evaluator: a live one that never got its first message, else a new session,
        appended to `evaluator_session_ids` before its first message."""
        project, number, card_id = key
        vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
        worktree = await asyncio.to_thread(git.create_card_worktree, number, card_id)
        card = await asyncio.to_thread(vault.read_card, card_id)
        session = card.current_evaluator
        snapshot = session and await self._retrying(f"Checking session {session}", partial(self._live, session, worktree))
        if not snapshot:
            title = f"{project} {vault.id} {card_id} review {len(card.evaluator_session_ids) + 1}: {card.title}"
            session = await self._start_session(project, agents.EVALUATOR, worktree, title)
            for previous in card.evaluator_session_ids:
                self.watcher.unwatch(previous)
            await asyncio.to_thread(vault.update_card, card_id, lambda c: c.evaluator_session_ids.append(session))
            snapshot = {}
        self.watcher.watch(session)
        if not _briefed(snapshot):
            message = await asyncio.to_thread(evaluator_message, self._project(project), vault, card_id, worktree)
            await self._retrying(f"Briefing evaluator {session}", partial(self.client.send_message, session, message))
            self._publish("card_assigned", project, number, card_id, session, role=EVALUATOR_ROLE)
        self._arm(key, "reviewing")

    async def _on_turn_end(self, session_id: str) -> None:
        """A generator/evaluator turn ended: hand its final message to the card transition, once per message."""
        owner = next((o for o in self.owners(session_id) if o.role in (GENERATOR_ROLE, EVALUATOR_ROLE)), None)
        if owner is None:
            return
        final = _final_message(await self.client.get_session(session_id))
        if final is None or self._handled.get(session_id) == final[0] or (session_id, final[0]) in self._inflight:
            return
        self._inflight.add((session_id, final[0]))
        key = (owner.project, owner.plan, owner.card)
        handler = self._generator_done if owner.role == GENERATOR_ROLE else self._evaluator_done
        # Outside the watcher task: the transition may unwatch this very session.
        self._spawn(self._card_job(key, partial(self._turn_ended, key, session_id, final[0], handler)))

    async def _turn_ended(self, key: CardKey, session: str, item: str, handler) -> None:
        """Card lock held: apply the final message only if it is still the session's latest (nothing was sent since).

        The message counts as handled only once applied (or found stale): after a failure the next trigger or
        tick tries again.
        """
        try:
            try:
                final = _final_message(await self.client.get_session(session))
            except OmnigentError as error:
                log.warning("%s PLAN-%03d %s: reading session %s failed; its turn end is checked again: %s", *key, session, error)
                return
            if final is not None and final[0] == item:
                await handler(key, session, final[1])
            self._handled[session] = item
        finally:
            self._inflight.discard((session, item))

    def _diverged(self, key: CardKey, role: str, divergences: list[str]) -> None:
        for divergence in divergences:
            log.warning("%s PLAN-%03d %s: %s final JSON diverges from the MCP calls (%s); the final JSON prevails", *key, role, divergence)

    async def _generator_done(self, key: CardKey, session: str, text: str) -> None:
        project, number, card_id = key
        vault = self.registry.plan_vault(project, number)
        card = await asyncio.to_thread(vault.read_card, card_id)
        if card.column != "executing" or card.attention == "blocked" or card.generator_session_id != session:
            return
        if card.pending_message:
            log.info("%s PLAN-%03d %s: generator turn end ignored, its session has not received the pending instructions yet", *key)
            return
        summary = _generator_summary(parse_final_json(text))
        if summary is None:
            log.info("%s PLAN-%03d %s: the generator turn ended without a valid final JSON; the card stays in Executing", *key)
            return
        divergences = []

        def review(card: Card) -> None:
            # The JSON summary replaces the entry card_submit wrote for this iteration.
            last = card.log[-1] if card.log else None
            submitted = last.text if last is not None and last.kind == "generator" and last.iteration == card.iteration else None
            if submitted is None:
                divergences.append("card_submit was not called")
            elif submitted != summary:
                divergences.append(f"the card_submit summary differs: {submitted!r}")
            entry = LogEntry(card.iteration, "generator", summary)
            if submitted is None:
                card.log.append(entry)
            else:
                card.log[-1] = entry
            card.column, card.review_start = "reviewing", len(card.evaluator_session_ids)
            for criterion in card.criteria:  # the new evaluation starts clean
                criterion.result = criterion.evidence = None

        await asyncio.to_thread(vault.update_card, card_id, review)
        self._diverged(key, GENERATOR_ROLE, divergences)
        self._disarm(key)
        self._publish("card_reviewing", project, number, card_id, session, divergences=divergences)
        await self._start_evaluator(key)

    async def _evaluator_done(self, key: CardKey, session: str, text: str) -> None:
        project, number, card_id = key
        vault = self.registry.plan_vault(project, number)
        card = await asyncio.to_thread(vault.read_card, card_id)
        if card.column != "reviewing" or card.attention == "blocked":
            return
        if session != card.current_evaluator or _verdict_recorded(card):
            log.info("%s PLAN-%03d %s: turn end of evaluator %s ignored, it is not the evaluator of the current review", *key, session)
            return
        verdict = _evaluator_verdict(parse_final_json(text))
        if verdict is None:
            log.info("%s PLAN-%03d %s: the evaluator turn ended without a valid final JSON; the card stays in Reviewing", *key)
            return
        final = {entry["id"]: entry for entry in verdict["criteria"]}
        divergences = []

        def record(card: Card) -> None:
            for criterion in card.criteria:
                entry = final.get(criterion.id)
                if entry is None:
                    divergences.append(f"{criterion.id} is missing from the final JSON")
                    continue
                result, evidence = entry["result"], entry["evidence"].strip()
                if criterion.result != result:
                    divergences.append(f"{criterion.id}: card_set_criterion recorded {criterion.result or 'no result'}, the final JSON says {result}")
                elif criterion.evidence != evidence:
                    divergences.append(f"{criterion.id}: the card_set_criterion evidence differs")
                criterion.result, criterion.evidence = result, evidence
            ids = {criterion.id for criterion in card.criteria}
            divergences.extend(f"{cid} in the final JSON is not a criterion of the card" for cid in final if cid not in ids)
            card.log.append(LogEntry(card.iteration, "evaluator", verdict["summary"].strip(), verdict["verdict"]))
            self._diverged(key, EVALUATOR_ROLE, divergences)

        if verdict["verdict"] == "approved":
            await asyncio.to_thread(vault.update_card, card_id, record)
            await self._merge(key)
            return

        def rejection(card: Card) -> str:
            return rejection_message(card, [c for c in card.criteria if c.result == "failed"], verdict["summary"])

        # The verdict and the way back are one write: a restart never applies the verdict twice.
        await self._send_back(key, "card_rejected", "the evaluator rejected the card", rejection, record)

    async def _send_back(self, key: CardKey, kind: str, reason: str, message: Callable[[Card], str], record=None) -> None:
        """A cycle ended without approval: `iteration + 1` and back to Executing with `message` owed to the generator
        session, or blocked at the cap; one write, after the optional `record` mutation."""
        project, number, card_id = key
        vault = self.registry.plan_vault(project, number)
        blocked = f"{MAX_ITERATIONS} iterations without approval; in the last one {reason}."

        def back(card: Card) -> None:
            if record is not None:
                record(card)
            card.iteration = min(card.iteration + 1, MAX_ITERATIONS)
            if card.iteration < MAX_ITERATIONS:
                card.column, card.pending_message = "executing", message(card)
            else:
                card.attention, card.pending_effect = "blocked", "card_blocked"
                card.log.append(LogEntry(card.iteration, "blocked", blocked))

        card = await asyncio.to_thread(vault.update_card, card_id, back)
        self._disarm(key)
        if card.attention == "blocked":
            await self._blocked(key, card, blocked)
            return
        self._publish(kind, project, number, card_id, iteration=card.iteration)
        await self._send_generator(key)

    async def _merge(self, key: CardKey) -> None:
        """Approved: merge into the Plan branch, commit, Done, notify, publish the Plan when complete and dispatch."""
        project, number, card_id = key
        vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
        merge = await asyncio.to_thread(git.merge_card, number, card_id)
        if not merge.merged:
            reason = f"merging the card into the Plan branch conflicted in {', '.join(merge.conflicts)}"
            await self._send_back(key, "card_merge_conflict", reason, lambda card: rebase_message(vault, card, merge.conflicts))
            return

        def finish() -> Card:
            git.commit_vault(vault, "card_merged", card_id)
            return vault.update_card(card_id, _set(column="done", pending_effect="card_done"))

        card = await asyncio.to_thread(finish)
        self._disarm(key)
        for session in filter(None, [card.generator_session_id, *card.evaluator_session_ids]):
            self.watcher.unwatch(session)
        self._publish("card_done", project, number, card_id, commit=merge.commit)
        await self._settle(key, card)
        self._spawn(self._publish_plan(project, number))
        await self.dispatch()

    async def _block(self, key: CardKey, reason: str) -> None:
        """`attention: blocked` with the reason in the iteration log, commit, notify and dispatch (a slot is free)."""
        project, number, card_id = key
        vault = self.registry.plan_vault(project, number)
        reason = reason.strip()

        def mutate(card: Card) -> None:
            card.attention, card.pending_effect = "blocked", "card_blocked"
            card.log.append(LogEntry(card.iteration, "blocked", reason))

        await self._blocked(key, await asyncio.to_thread(vault.update_card, card_id, mutate), reason)

    async def _blocked(self, key: CardKey, card: Card, reason: str) -> None:
        """After the card was written blocked (with its owed effects): email, commit and dispatch (a slot is free)."""
        project, number, card_id = key
        self._disarm(key)
        log.warning("%s PLAN-%03d %s blocked: %s", *key, reason)
        self._publish("card_blocked", project, number, card_id, reason=reason)
        await self._settle(key, card)
        await self.dispatch()

    async def _settle(self, key: CardKey, card: Card) -> None:
        """Deliver the effects a Done/blocked write left owed (`pending_effect`): the email, then the vault commit
        together with clearing the marker. Also run at startup, so delivery is at least once."""
        project, number, card_id = key
        vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
        transition = card.pending_effect
        if transition == "card_blocked":
            self.notifier.card_blocked(project, number, card, next(e.text for e in reversed(card.log) if e.kind == "blocked"))
        else:
            self.notifier.card_done(project, number, card)

        def commit() -> None:
            vault.settle_card(card_id)
            try:
                git.commit_vault(vault, transition, card_id)
            except GitError:
                vault.settle_card(card_id, transition)  # still owed: the tick tries again
                raise

        await asyncio.to_thread(commit)

    async def _publish_plan(self, project: str, number: int) -> None:
        """With every card in Done: push the Plan branch and open its PR, retried with backoff (and at startup)."""
        attempts = self.config.session_start_attempts
        for attempt in range(1, attempts + 1):
            if await self._try_publish(project, number, attempt, attempts):
                return
            if attempt < attempts:
                await asyncio.sleep(self._backoff(attempt))

    async def _try_publish(self, project: str, number: int, attempt: int, attempts: int) -> bool:
        """One publish attempt; True unless it failed. A Plan with a recorded PR (`PR.md`) is never published again."""
        async with self._lock((project, number, "PR")):
            vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
            if await asyncio.to_thread(vault.pull_request):
                return True
            cards = await asyncio.to_thread(vault.list_cards)
            if not cards or any(card.column != "done" for card in cards):
                return True
            spec = await asyncio.to_thread(vault.read_spec)
            try:
                url = await asyncio.to_thread(git.publish_plan, number, f"{vault.id}: {spec.title or vault.slug}", _pr_body(vault, spec, cards))
            except GitError as error:
                log.error("%s %s: publishing the Plan failed (attempt %d of %d): %s", project, vault.id, attempt, attempts, error)
                self._publish("plan_publish_failed", project, number, None, error=str(error), attempt=attempt)
                return False
            await asyncio.to_thread(vault.record_pull_request, url)
            self._publish("plan_published", project, number, None, url=url)
            return True

    # --- Stage timeouts ----------------------------------------------------------

    def _arm(self, key: CardKey, column: str) -> None:
        self._disarm(key)
        timeout = self.config.executing_timeout if column == "executing" else self.config.reviewing_timeout
        self._timers[key] = asyncio.create_task(self._expire(key, column, timeout))

    def _disarm(self, key: CardKey) -> None:
        task = self._timers.pop(key, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _expire(self, key: CardKey, column: str, timeout: float) -> None:
        """Block the card when it is still in `column` after `timeout`; a pending question to the user re-arms it."""
        while True:
            await asyncio.sleep(timeout)
            async with self._lock(key):
                if self._timers.get(key) is not asyncio.current_task():
                    return
                vault = self.registry.plan_vault(key[0], key[1])
                card = await asyncio.to_thread(vault.read_card, key[2])
                if card.column != column or card.attention == "blocked":
                    return
                if card.attention != "question":
                    await self._block(key, f"{column.capitalize()} exceeded its timeout of {timeout:g} seconds.")
                    return

    # --- Retry ---------------------------------------------------------------------

    async def retry(self, project: str, number: int, card: str, instructions: str | None = None) -> None:
        """Retry a blocked card: `iteration` 0, `attention: none`, back to Executing in its generator session
        (a new one when it has none or it is gone), with the optional instructions in the message."""
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        key = (project, number, card)
        async with self._lock(key):
            current = await asyncio.to_thread(vault.read_card, card)
            if current.attention != "blocked":
                raise EngineError(f"{card} is not blocked; Retry applies only to a blocked card")
            message = retry_message(current, instructions)
            await asyncio.to_thread(vault.update_card, card, _set(iteration=0, attention="none", column="executing", pending_message=message))
            self._publish("card_retried", project, number, card, instructions=instructions.strip() if instructions else None)
            await self._guard(key, partial(self._send_generator, key))
