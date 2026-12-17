"""Deterministic engine (no LLM): Plans from Specification to Planning, and cards from Backlog to Done.

Cards are addressed as "SPEC", "PLAN" or "CARD-<kk>". Every write goes through the vault layer and every
state change is published on the EventBus. Kinds: plan_created, specifier_restarted, spec_approved,
planning_started, plan_approved, regenerated, plan_rejected, question_asked, question_answered,
question_resolved, document_stalled; card_dispatched, card_assigned (a new generator/evaluator session, `role`),
card_reviewing, card_rejected, card_merge_conflict, card_done, card_blocked (`reason`), card_retried,
plan_published (`url`) and plan_publish_failed (`error`, `attempt`).

Active agent sessions (the global `max_concurrent_agents` budget, SPEC "Startup") are derived from the files: the
generator of each card in Executing and the evaluator of each card in Reviewing (also while being started), the
specifier/planner of each Plan whose SPEC/PLAN is worked on and has a session (or whose start is in flight), each
blocked card whose turn is not interrupted yet, and each unreadable vault file (a slot that cannot be proven free).
Every new session goes through the limit: Backlog cards, retried cards, a new Plan's specifier and the planner after
the SPEC approval wait for a free slot (persisted: Backlog, `awaiting_slot`, a document without session) and the
dispatcher starts them, oldest Plan first, then its document, then card number. A replacement for a gone session of
an active card or document keeps its slot; messages to an existing session are not gated.

`iteration` counts the Executing -> Reviewing cycles that ended without approval (a rejection or a merge
conflict); the third one blocks the card.

Robustness rules, also across restarts:
- Only current agent output moves a card: the current review's evaluator is the one appended since the card
  entered Reviewing (`Card.review_start`), a review whose verdict is in the log is over, and a final JSON counts
  only once the instructions owed to the session (`pending_message`) were delivered, and only if it came after
  the last message the engine sent (a user chat in between does not hide it).
- A recorded session that never got a message gets its full first message; a gone session is replaced (and
  the old one archived). Every send, liveness check and git step is retried with backoff before a card blocks.
- Effects owed by a transition (the Done/blocked email and commit, an approval commit) are written with it
  (`pending_effect`) and delivered at least once.
- The periodic tick (Symphony poll loop) is the backstop: it dispatches, reconciles every idle active card and
  document session, clears questions Omnigent no longer has, recreates missing cards, settles owed effects and
  publishes complete Plans.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from omnimaestro import agents
from omnimaestro.agent_context import (
    ENGINE_HEADER, evaluator_message, generator_message, planner_message, planner_reprompt_message, rebase_message,
    rejection_message, reprompt_message, retry_message, specifier_message,
)
from omnimaestro.agents import OmnigentSetup
from omnimaestro.config import Config
from omnimaestro.events import Event, EventBus
from omnimaestro.gitops import GitError, card_branch
from omnimaestro.mcp_server import EVALUATOR as EVALUATOR_ROLE
from omnimaestro.mcp_server import GENERATOR as GENERATOR_ROLE
from omnimaestro.mcp_server import PLANNER as PLANNER_ROLE
from omnimaestro.mcp_server import Owner
from omnimaestro.notifications import Notifier
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import OmnigentAPIError, OmnigentClient, last_assistant_text
from omnimaestro.projects import Project
from omnimaestro.registry import Registry
from omnimaestro.vault import _LOCK as VAULT_LOCK
from omnimaestro.vault import MAX_ITERATIONS, RESULTS, VERDICTS, Card, Document, LogEntry, PlanVault, VaultError, allocate_plan_number, slugify
from omnimaestro.watcher import SessionWatcher

log = logging.getLogger(__name__)

SPEC, PLAN = "SPEC", "PLAN"
ACTIONS = ("accept", "decline", "cancel")
ACTIVE_COLUMNS = ("executing", "reviewing")
RUNNER_TIMEOUT, RUNNER_POLL = 30.0, 0.5  # relaunch of an offline runner
MAX_REPROMPTS = 2  # re-prompts after a turn without the required final JSON (or plan_submit) before giving up
REJECTING = "REJECTING"  # marker file of a Reject in progress, in the Plan folder
FENCE_RE = re.compile(r"```(?:json)?[ \t]*\n(.*?)```", re.DOTALL)

CardKey = tuple[str, int, str]  # (Project, Plan number, card id, or SPEC/PLAN for the documents)


class EngineError(Exception):
    """Action refused by the engine rules; nothing was changed."""


class SessionStartError(OmnigentError):
    """An agent session could not be started, retries with backoff included."""


class PlanRejected(EngineError):
    """The Plan was rejected while a job was working on it; the job stops quietly."""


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


def _generator_problem(text: str | None) -> str | None:
    """Why `text` is not a valid generator final JSON `{status: "completed", summary}` (None when valid)."""
    final = parse_final_json(text)
    if final is None:
        return "no JSON object was found in the final message"
    if final.get("status") != "completed":
        return '`status` must be "completed"'
    if not isinstance(final.get("summary"), str) or not final["summary"].strip():
        return "`summary` must be a non-empty string"
    return None


def _evaluator_problem(text: str | None) -> str | None:
    """Why `text` is not a valid evaluator final JSON `{verdict, criteria: [{id, result, evidence}], summary}`."""
    final = parse_final_json(text)
    if final is None:
        return "no JSON object was found in the final message"
    if final.get("verdict") not in VERDICTS:
        return "`verdict` must be approved or rejected"
    criteria = final.get("criteria")
    if not isinstance(criteria, list) or not all(
        isinstance(c, dict) and isinstance(c.get("id"), str) and c.get("result") in RESULTS and isinstance(c.get("evidence"), str) for c in criteria
    ):
        return "`criteria` must be a list of {id, result: passed | failed, evidence}"
    if not isinstance(final.get("summary"), str):
        return "`summary` must be a string"
    return None


PROBLEMS = {GENERATOR_ROLE: _generator_problem, EVALUATOR_ROLE: _evaluator_problem}


def _user_text(item: dict) -> str:
    return "".join(part.get("text", "") for part in item.get("content") or [] if isinstance(part, dict))


@dataclass(frozen=True)
class TurnEnd:
    key: str  # the agent message that ends the turn
    text: str  # the latest valid final message since the engine's last message, else the turn's last agent text
    awaited: bool  # the last user message is the engine's (not a user chat)


def _turn_end(snapshot: dict, problem: Callable[[str | None], str | None]) -> TurnEnd | None:
    """The turn that just ended: idle, nothing queued, and the agent spoke last.

    Omnigent snapshots hold the latest 100 items; when the engine's last message is older, the whole window comes
    after it and counts. The re-prompt count is kept in the vault, never inferred from this window.
    """
    if snapshot.get("status") != "idle" or snapshot.get("pending_inputs"):
        return None
    messages = [item for item in snapshot.get("items") or [] if isinstance(item, dict) and item.get("type") == "message"]
    if not messages or messages[-1].get("role") != "assistant":
        return None
    users = [n for n, item in enumerate(messages) if item.get("role") == "user"]
    ours = [n for n in users if _user_text(messages[n]).startswith(ENGINE_HEADER)]
    since = messages[ours[-1] + 1 :] if ours else messages
    texts = [text for item in since if item.get("role") == "assistant" and (text := last_assistant_text([item])) is not None]
    valid = [text for text in texts if problem(text) is None]
    awaited = not users or users[-1] in ours
    return TurnEnd(messages[-1].get("id") or str(len(messages)), valid[-1] if valid else (texts[-1] if texts else ""), awaited)


def _pr_body(vault: PlanVault, spec: Document, cards: list[Card]) -> str:
    """Plan title, the first paragraph of the SPEC and the list of cards."""
    summary = next((block.strip() for block in spec.body.split("\n\n") if block.strip() and not block.lstrip().startswith(("#", "---"))), "")
    lines = [f"# {vault.id}: {spec.title or vault.slug}", ""] + ([summary, ""] if summary else [])
    lines += ["## Cards", "", *(f"- {card.id}: {card.title}" for card in cards), ""]
    lines.append("Opened by Omnimaestro: every card was approved by its evaluator and merged into this branch.")
    return "\n".join(lines) + "\n"


SNAPSHOT_ITEMS = 100  # Omnigent's snapshot holds the latest 100 items


def _messages_in(items) -> bool:
    return any(isinstance(item, dict) and item.get("type") == "message" for item in items or [])


def _running_session(card: Card) -> str | None:
    """The session working on the card now (its turn is interrupted when the card blocks)."""
    return card.current_evaluator if card.column == "reviewing" else card.generator_session_id


def _verdict_recorded(card: Card) -> bool:
    """The current review is over: its evaluator verdict is the latest entry of the iteration log."""
    return bool(card.log) and card.log[-1].kind == "evaluator"


def _delivered(session: str, text: str | None, card: Card) -> None:
    """After a successful send: the session is recorded as briefed, the delivered instructions are cleared (only if
    still the same), and the re-prompt count starts again."""
    if session not in card.briefed_sessions:
        card.briefed_sessions.append(session)
    if text is not None and card.pending_message == text:
        card.pending_message = None
    card.reprompts = 0


def _owed(transition: str) -> str:
    """A marker for an owed effect, unique per transition (compare-and-set never takes a newer one for it)."""
    return f"{transition}@{secrets.token_hex(4)}"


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


def _require_review(kind: str, document: Document | None, expected_updated_at: str | None) -> Document:
    if document is None or document.status != "under_review":
        status = document.status if document else "not written yet"
        raise EngineError(f"The {kind} is {status}; Approve and Regenerate apply only to a {kind} under review")
    if expected_updated_at is not None and document.updated_at != expected_updated_at:
        raise EngineError(f"The {kind} changed since it was opened (updated at {document.updated_at}); review it again")
    return document


def _document(vault: PlanVault, label: str) -> Document | None:
    return vault.read_spec() if label == SPEC else vault.read_plan()


def _target(vault: PlanVault, card: str):
    """The SPEC/PLAN Document or the Card whose questions are asked."""
    return _document(vault, card) if card in (SPEC, PLAN) else vault.read_card(card)


def _question(vault: PlanVault, card: str) -> dict | None:
    target = _target(vault, card)
    return getattr(target, "question", None)


def _pending_of(target) -> list[dict]:
    """The pending questions of an already read Document or Card."""
    return [q for q in [getattr(target, "question", None), *getattr(target, "queued_questions", [])] if q] if target is not None else []


def _pending_questions(vault: PlanVault, card: str) -> list[dict]:
    """The current question first, then the queued ones."""
    target = _target(vault, card)
    return [q for q in [getattr(target, "question", None), *getattr(target, "queued_questions", [])] if q]


def _set_questions(vault: PlanVault, card: str, questions: list[dict]) -> None:
    """The first question is the current one (`attention: question`), the others wait; a blocked card stays blocked."""
    current, queued = (questions[0] if questions else None), questions[1:]
    if card == SPEC:
        vault.write_spec(question=current, queued_questions=queued)
    elif card == PLAN:
        vault.write_plan(question=current, queued_questions=queued)
    else:

        def mutate(target: Card) -> None:
            target.question, target.queued_questions = current, queued
            if current is not None and target.attention == "none":
                target.attention = "question"
            elif current is None and target.attention == "question":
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
        self._locks: dict[tuple, asyncio.Lock] = {}  # serializes the transitions of each card and document
        self._starting: set[tuple] = set()  # cards/documents/PRs whose start is in flight (no double start)
        self._timers: dict[CardKey, asyncio.Task] = {}  # stage timeout of each active card
        self._jobs: set[asyncio.Task] = set()
        self._handled: dict[str, str] = {}  # session -> last final message applied (or found stale)
        self._inflight: set[tuple[str, str]] = set()  # (session, final message) being applied
        self._rejected: set[tuple[str, int]] = set()  # Plans being (or already) rejected: their jobs stop
        self._creating: Counter = Counter()  # Plans being created per Project (their SPEC has no session yet)
        self._ticking = False

    async def start(self) -> None:
        """Startup reconciliation in the background (the app starts serving at once), then the periodic tick."""
        self._spawn(self._startup())
        if not self._ticking:
            self._ticking = True
            self._loop = asyncio.get_running_loop()
            self.events.subscribe(self._on_bus_event)
            self._spawn(self._tick_loop())

    def _on_bus_event(self, event: Event) -> None:
        """SPEC/PLAN submitted (MCP thread): deliver the owed "submitted for review" email."""
        if event.kind in ("spec_submitted", "plan_submitted"):
            label = SPEC if event.kind == "spec_submitted" else PLAN
            job = partial(self._document_email_job, event.project, event.plan, label)
            self._loop.call_soon_threadsafe(self._start_once, (event.project, event.plan, label, "email"), job)

    async def _startup(self) -> None:
        """Idempotent; the index was rebuilt from the files by the app. Every step is guarded: one broken card or
        Plan is logged and left to the tick, never a failed startup."""
        for plan in self.registry.index.plans():  # an interrupted Reject is finished first
            if (Path(plan["path"]) / REJECTING).exists():
                self._rejected.add((plan["project"], plan["number"]))
                self._spawn(self._guarded(f"finishing the Reject of {plan['project']} PLAN-{plan['number']:03d}", partial(self.reject, plan["project"], plan["number"])))
        await self._reconcile_all(startup=True)

    async def _guarded(self, what: str, call: Callable[[], Awaitable]) -> None:
        try:
            await call()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Engine: %s failed; the tick tries again", what)

    async def _reconcile_all(self, *, startup: bool = False) -> None:
        """One reconciliation pass (startup and every tick)."""
        await self._guarded("settling owed effects", self._settle_owed)
        for plan in self.registry.index.plans():
            if (plan["project"], plan["number"]) not in self._rejected:
                await self._guarded(f"reconciling {plan['project']} PLAN-{plan['number']:03d}", partial(self._reconcile_plan, plan, startup))
        for row in self.registry.index.cards():
            key = (row["project"], row["plan_number"], row["id"])
            if row["column"] in ACTIVE_COLUMNS and row["attention"] != "blocked" and key[:2] not in self._rejected and not self._lock(key).locked():
                attempt = 1 if startup else self.config.session_start_attempts  # the tick needs no extra re-check chain
                await self._guarded(f"reconciling {key}", partial(self._reconcile_card, row, attempt))
                if not startup and key not in self._starting:
                    await self._guarded(f"re-checking the turn end of {key}", partial(self._recheck_turn_end, key))
        self._publish_done_plans(self.registry.index.cards())
        await self._guarded("dispatching", self.dispatch)

    async def close(self) -> None:
        tasks = [*self._timers.values(), *self._jobs]
        self._timers.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.watcher.close()

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.tick_interval)
            await self._guarded("the engine tick", self._reconcile_all)

    async def _recheck_turn_end(self, key: CardKey) -> None:
        """The tick re-checks the current session of an active card for a final message not applied yet."""
        card = await asyncio.to_thread(self.registry.plan_vault(key[0], key[1]).read_card, key[2])
        if card.column == "executing" and not card.pending_message:
            session = card.generator_session_id
        elif card.column == "reviewing" and not _verdict_recorded(card):
            session = card.current_evaluator
        else:
            return
        if session:
            await self._on_turn_end(session)

    # --- Helpers ----------------------------------------------------------------

    def _project(self, name: str) -> Project:
        if name not in self.registry.projects:
            raise EngineError(f"Unknown Project {name!r}")
        return self.registry.projects[name]

    def _publish(self, kind: str, project: str, plan: int, card: str | None, session: str | None = None, **data) -> None:
        self.events.publish(Event(kind, project, plan, card, session, data))

    def _backoff(self, attempt: int) -> float:
        """Delay after the failed `attempt` (Symphony): min(base * factor ** (attempt - 1), max)."""
        config = self.config
        return min(config.session_start_base_delay * config.session_start_backoff_factor ** (attempt - 1), config.session_start_max_delay)

    async def _retrying(self, what: str, call: Callable[[], Awaitable], *, errors: tuple = (OmnigentError,), attempts: int | None = None):
        """`call()`, retried on `errors` with the session-start backoff; the last error is raised."""
        attempts = attempts or self.config.session_start_attempts
        for attempt in range(1, attempts + 1):
            try:
                return await call()
            except errors as error:
                if attempt == attempts:
                    raise
                delay = self._backoff(attempt)
                log.warning("%s failed (attempt %d of %d), retrying in %gs: %s", what, attempt, attempts, delay, error)
                await asyncio.sleep(delay)

    async def _git(self, what: str, function, *args):
        """A git step in a thread, retried with backoff on git errors (e.g. a transient index.lock)."""
        return await self._retrying(what, partial(asyncio.to_thread, function, *args), errors=(GitError,))

    async def _start_session(self, project: str, number: int, agent: str, workspace: Path, title: str, *, attempts: int | None = None) -> str:
        """The single place where agent sessions are created, retried with exponential backoff (Symphony).

        A session created for a Plan rejected meanwhile is archived at once.
        """
        if (project, number) in self._rejected:
            raise PlanRejected(f"{project} PLAN-{number:03d} was rejected")

        async def create() -> str:
            if project not in self.setup.project_ids:
                self.setup.project_ids[project] = await self.client.ensure_project(project)
            session = await self.client.create_session(
                agent_id=self.setup.agent_ids[agent], project_id=self.setup.project_ids[project], host_id=self.setup.host_id, workspace=workspace, title=title,
            )
            return session["id"]

        attempts = attempts or self.config.session_start_attempts
        try:
            session = await self._retrying(f"Starting the {agent} session {title!r}", create, attempts=attempts)
        except OmnigentError as error:
            raise SessionStartError(f"The {agent} session could not be started after {attempts} attempts: {error}") from error
        if (project, number) in self._rejected:
            await self._archive(session)
            raise PlanRejected(f"{project} PLAN-{number:03d} was rejected")
        return session

    async def _archive(self, session: str | None) -> None:
        """Best effort: a replaced or orphaned session is archived (and no longer watched)."""
        if not session:
            return
        self.watcher.unwatch(session)
        try:
            await self.client.archive_session(session)
        except OmnigentError as error:
            log.warning("Archiving session %s failed: %s", session, error)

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

    async def _briefed(self, session: str, snapshot: dict, recorded: bool) -> bool:
        """The session got its first message: recorded in the vault once sent; otherwise (sessions briefed before the
        record existed) a message or queued input in the snapshot, paging from the oldest items when the 100-item
        window is full, so a long tool-only stretch never reads as "unbriefed"."""
        if recorded or snapshot.get("pending_inputs") or _messages_in(snapshot.get("items")):
            return True
        if len(snapshot.get("items") or []) < SNAPSHOT_ITEMS:
            return False
        page = await self.client.list_items(session, limit=SNAPSHOT_ITEMS, order="asc")
        return _messages_in(page.get("data"))

    async def _live(self, session: str, workspace: Path) -> dict | None:
        """Snapshot (with items) of the session if it exists, is not archived and has (or got, relaunched) an online
        runner; None only when it is definitely gone. Transient errors are raised (the caller checks again later)."""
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
            runner = (await self.client.relaunch_runner(self.setup.host_id, session, workspace))["runner_id"]  # clear, then launch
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

    # --- Plan creation and the document sessions (specifier, planner) -----------

    async def create_plan(self, project: str, title: str, description: str) -> PlanVault:
        """Branch + Plan worktree, SPEC card (`under_development`) and a specifier session started with the description.

        Returns once the Plan is written: a specifier that cannot be started at once is started in the background.
        """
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

        self._creating[project] += 1
        try:
            vault, worktree = await asyncio.to_thread(prepare)
            session = await self._brief_document_now((project, vault.number, SPEC), fresh=True)
        finally:
            self._creating[project] -= 1
        self._publish("plan_created", project, vault.number, SPEC, session, title=title)
        return vault

    async def _brief_document_now(self, key: CardKey, *, fresh: bool = False, claimed: bool | None = None) -> str | None:
        """A user request (new Plan, SPEC approval, Regenerate): one quick attempt, the full backoff in the background.

        A document without a session needs a new one, so a free agent slot first; without one it waits for the
        dispatcher (oldest Plan first). Messages to an existing session are not gated.
        """
        if claimed is None:  # a document without a session needs a slot (`claimed` given: the caller decided)
            document = await asyncio.to_thread(_document, self.registry.plan_vault(key[0], key[1]), key[2])
            claimed = document is None or not document.session_id
            if claimed and not await self._claim(key):
                log.info("%s PLAN-%03d %s waits for a free agent slot", *key)
                return None
        try:
            async with self._lock(key):
                session = await self._brief_document(key, attempts=1, fresh=fresh)
        except OmnigentError as error:
            log.warning("%s PLAN-%03d %s: starting the agent session failed, retrying in the background: %s", *key, error)
            self._spawn(self._claimed_document_job(key) if claimed else self._document_job(key))
            return None
        if claimed:
            self._starting.discard(key)
        return session

    async def _claim(self, key: tuple) -> bool:
        """Reserve a free agent slot for a new document session (released once its session id counts instead)."""
        async with self._dispatch_lock:
            if key in self._starting or self.config.max_concurrent_agents - self.active_sessions() <= 0:
                return False
            self._starting.add(key)
            return True

    async def _claimed_document_job(self, key: CardKey) -> None:
        try:
            await self._document_job(key)
        finally:
            self._starting.discard(key)

    async def _document_job(self, key: CardKey) -> None:
        """Background (re)start/briefing of a document session; re-checked under the lock: the document must still
        be in its stage and worked on (or owe instructions)."""
        async with self._lock(key):
            if key[:2] in self._rejected:
                return
            vault = self.registry.plan_vault(key[0], key[1])
            document = await asyncio.to_thread(_document, vault, key[2])
            stage = await asyncio.to_thread(vault.stage)
            if stage != ("specification" if key[2] == SPEC else "planning"):
                return
            if document is not None and document.status != "under_development" and not document.pending_message:
                return
            try:
                await self._brief_document(key)
            except PlanRejected:
                pass

    async def _brief_document(self, key: CardKey, *, attempts: int | None = None, fresh: bool = False) -> str:
        """Make sure the SPEC/PLAN session exists and got its first message and any owed instructions (`pending_message`).

        Document lock held. A missing or gone session is (re)started (the gone one archived); the session id is
        written before its first message, and the owed instructions are cleared only once delivered.
        """
        project, number, label = key
        vault = self.registry.plan_vault(project, number)
        worktree = await asyncio.to_thread(self.registry.gits[project].create_plan_worktree, number)
        document = await asyncio.to_thread(_document, vault, label)
        session, pending = (document.session_id, document.pending_message) if document else (None, None)
        snapshot = session and await self._retrying(f"Checking session {session}", partial(self._live, session, worktree), attempts=attempts)
        restarted = not snapshot
        if restarted:
            await self._archive(session)
            agent, kind = (agents.SPECIFIER, "SPEC") if label == SPEC else (agents.PLANNER, "PLAN")
            title = (await asyncio.to_thread(vault.read_spec)).title or vault.slug
            session = await self._start_session(project, number, agent, worktree, f"{project} {vault.id} {kind}: {title}", attempts=attempts)
            # Written before the first message: the agent's MCP calls are authorized from the files.
            await asyncio.to_thread(vault.write_spec if label == SPEC else vault.write_plan, session_id=session)
            snapshot = {}
        self.watcher.watch(session)
        recorded = not restarted and document is not None and document.briefed_session == session
        briefed = await self._briefed(session, snapshot, recorded)
        text = None if briefed else await asyncio.to_thread(self._document_first_message, vault, label, worktree)
        text = "\n".join(filter(None, [text, pending])) or None
        if text:
            await self._retrying(f"Sending to session {session}", partial(self.client.send_message, session, text), attempts=attempts)
            await asyncio.to_thread(vault.settle_document, label, session, field="briefed_session")
            await asyncio.to_thread(vault.settle_document, label, 0, field="reprompts")
        if pending:  # cleared only if no newer instructions came meanwhile
            await asyncio.to_thread(vault.settle_document, label, None, field="pending_message", if_value=pending)
        if restarted and label == SPEC and not fresh:
            self._publish("specifier_restarted", project, number, SPEC, session)
        elif restarted and label == PLAN:
            self._publish("planning_started", project, number, PLAN, session)
        return session

    def _document_first_message(self, vault: PlanVault, label: str, worktree: Path) -> str:
        project = self._project(vault.project)
        if label == PLAN:
            return planner_message(project, vault, worktree)
        spec = vault.read_spec()
        title = spec.title or vault.slug
        return specifier_message(project, vault, worktree, title, spec.description or title)

    async def _reconcile_plan(self, plan: dict, startup: bool = False) -> None:
        """The SPEC/PLAN session of a Plan in Specification/Planning: started if missing, replaced if gone, briefed
        if it never got its first message, owed instructions delivered, stale questions cleared."""
        project, number = plan["project"], plan["number"]
        if plan["stage"] == "execution":
            await self._ensure_cards(project, number)
            return
        label = SPEC if plan["stage"] == "specification" else PLAN
        session = plan["spec_session_id"] if label == SPEC else plan["plan_session_id"]
        active = plan["spec_status"] == "under_development" if label == SPEC else plan["plan_status"] in (None, "under_development")
        key = (project, number, label)
        if key in self._starting or self._lock(key).locked():
            return
        if not session:
            return  # a new session needs a free slot: the dispatcher starts it
        self.watcher.watch(session)
        if not active:
            return
        vault = self.registry.plan_vault(project, number)
        document = await asyncio.to_thread(_document, vault, label)
        try:
            snapshot = await self._live(session, self.registry.gits[project].plan_worktree(number))
        except OmnigentError as error:
            log.warning("%s PLAN-%03d %s: checking session %s failed, checked again at the next tick: %s", project, number, label, session, error)
            return
        await self._drop_stale_questions(vault, label, snapshot, _pending_of(document))
        if snapshot is None or document.pending_message or not await self._briefed(session, snapshot, document.briefed_session == session):
            log.info("%s PLAN-%03d %s: session %s is gone, never briefed or owed instructions; fixing it", project, number, label, session)
            self._start_once(key, partial(self._document_job, key))
            return
        await self._record_snapshot_questions(session, snapshot)
        if label == PLAN:  # a planner turn end lost on a connected stream
            await self._on_turn_end(session)

    async def _record_snapshot_questions(self, session: str, snapshot: dict) -> None:
        """Questions only the stream announced, recovered from the snapshot (`_on_elicitation` deduplicates)."""
        for elicitation in snapshot.get("pending_elicitations") or []:
            if isinstance(elicitation, dict) and elicitation.get("elicitation_id"):
                await self._on_elicitation(session, {"elicitation_id": elicitation["elicitation_id"], "params": elicitation.get("params") or {}})

    async def _ensure_cards(self, project: str, number: int) -> None:
        """A Plan in execution without its cards (stopped between the PLAN approval and the card files) gets them."""
        vault = self.registry.plan_vault(project, number)
        if not vault.cards_dir.is_dir():
            log.info("%s %s: approved PLAN without cards; creating them", project, vault.id)
            await asyncio.to_thread(vault.create_cards)

    # --- Approve / Regenerate / Reject ------------------------------------------

    async def approve(self, project: str, number: int, card: str, edits: str | None = None, *, expected_updated_at: str | None = None) -> None:
        """Save the edits (empty = none), freeze the document, commit it and advance: SPEC -> Planning, PLAN -> cards in Backlog.

        `expected_updated_at` (the document's `updated_at` the user reviewed) refuses to approve a newer submission
        unseen. Raises EngineError, VaultError, or PlanValidationError for edits that break the PLAN structure.
        The approval commit is an owed effect: a failing commit never undoes the approval.
        """
        if card not in (SPEC, PLAN):
            raise EngineError(f"Approve applies to SPEC or PLAN, not {card}")
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        edits = edits if edits and edits.strip() else None
        transition = "spec_approved" if card == SPEC else "plan_approved"

        def freeze() -> tuple[Document, list[str]]:
            with VAULT_LOCK:
                if card == SPEC:
                    document = _require_review(SPEC, vault.read_spec(), expected_updated_at)
                    vault.write_spec(body=edits, status="approved", question=None, queued_questions=[], pending_effect=transition)
                    return document, []
                document = _require_review(PLAN, vault.read_plan(), expected_updated_at)
                vault.write_plan(body=edits, status="approved", question=None, queued_questions=[], pending_effect=transition)
            try:
                cards = [c.id for c in vault.create_cards()]
            except (OSError, VaultError):
                log.exception("%s %s: creating the cards failed; the tick creates them", project, vault.id)
                cards = []
            return document, cards

        self._creating[project] += 1  # the planner is started by this request, not by the dispatcher
        try:
            document, cards = await asyncio.to_thread(freeze)
            self.watcher.unwatch(document.session_id)
            await self._guarded(f"the {transition} commit", partial(self._document_commit_job, project, number, card))
            if card == SPEC:
                self._publish("spec_approved", project, number, SPEC, document.session_id)
                await self._brief_document_now((project, number, PLAN))
        finally:
            self._creating[project] -= 1
        if card == PLAN:
            self._publish("plan_approved", project, number, PLAN, document.session_id, cards=cards)
            await self.dispatch()

    async def _document_commit_job(self, project: str, number: int, label: str) -> None:
        """The approval commit a SPEC/PLAN still owes (`pending_effect`): the marker is compare-and-set cleared with the
        commit (restored on failure, for the tick)."""
        vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
        document = await asyncio.to_thread(_document, vault, label)
        if document is None or not document.pending_effect:
            return
        marker = document.pending_effect

        def commit() -> None:
            vault.settle_document(label, None, if_value=marker)
            try:
                git.commit_vault(vault, marker)
            except BaseException:  # also when cancelled (shutdown): still owed, the tick tries again
                vault.settle_document(label, marker, if_value=None)
                raise

        async with self._lock((project, number, "PR")):  # never pushed while this commit is in flight
            await self._git(f"The {vault.id} {marker} commit", commit)

    async def _document_email_job(self, project: str, number: int, label: str) -> None:
        """The "submitted for review" email a SPEC/PLAN still owes, retried (bounded); a newer submission's marker,
        written meanwhile, is sent next."""
        vault = self.registry.plan_vault(project, number)
        while True:
            document = await asyncio.to_thread(_document, vault, label)
            if document is None or not document.pending_email:
                return
            notify = self.notifier.spec_submitted if label == SPEC else self.notifier.plan_submitted
            await self._send_email(f"The {vault.id} {label} submitted email", partial(notify, project, number, document))
            await asyncio.to_thread(vault.settle_document, label, None, field="pending_email", if_value=document.pending_email)

    async def regenerate(self, project: str, number: int, card: str, instructions: str, edits: str | None = None, *, expected_updated_at: str | None = None) -> None:
        """Save the edits and set the status back to `under_development` with `instructions` owed to the responsible
        session (one write), then deliver exactly `instructions` (in the background when the session is not reachable)."""
        if card not in (SPEC, PLAN):
            raise EngineError(f"Regenerate applies to SPEC or PLAN, not {card}")
        if not instructions or not instructions.strip():
            raise EngineError("Regenerate needs instructions for the agent; nothing was sent")
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        edits = edits if edits and edits.strip() else None

        key = (project, number, card)
        current = await asyncio.to_thread(_document, vault, card)
        previous = current.session_id if current else None
        try:  # a document under review holds no slot: replacing its gone session needs one
            gone = not previous or await self._live(previous, self.registry.gits[project].plan_worktree(number)) is None
        except OmnigentError:
            gone = False  # unknown: the instructions go to it, retried, and the tick replaces it if it is gone

        def reopen(waits: bool) -> str:
            with VAULT_LOCK:
                write = vault.write_spec if card == SPEC else vault.write_plan
                document = _require_review(card, _document(vault, card), expected_updated_at)
                if waits:  # no session until a slot is free (cleared first: never worked on with the gone session)
                    vault.settle_document(card, None, field="session_id")
                write(body=edits, status="under_development", pending_message=instructions)
            return document.session_id

        self._creating[project] += 1
        try:
            claimed = gone and await self._claim(key)
            try:
                session = await asyncio.to_thread(reopen, gone and not claimed)
            except BaseException:
                if claimed:
                    self._starting.discard(key)
                raise
            if gone and not claimed:
                await self._archive(previous)
                log.info("%s PLAN-%03d %s waits for a free agent slot", *key)
            else:
                await self._brief_document_now(key, claimed=claimed)
        finally:
            self._creating[project] -= 1
        self._publish("regenerated", project, number, card, session)

    async def reject(self, project: str, number: int) -> None:
        """Archive every Omnigent session of the Plan, then delete its worktrees, branches, folder and index entry.

        A `REJECTING` marker is written first, so an interrupted Reject is finished at startup; jobs still running
        for the Plan stop, and a session they create meanwhile is archived.
        """
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        self._rejected.add((project, number))
        await asyncio.to_thread((vault.path / REJECTING).write_text, "")

        def sessions() -> list[str]:
            spec, plan = vault.read_spec(), vault.read_plan()
            ids = [spec.session_id, plan and plan.session_id]
            for card in vault.list_cards(strict=False):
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
            self._handled.pop(session, None)
        await asyncio.to_thread(self.registry.gits[project].reject_plan, vault)
        for key in [key for key in self._locks if key[:2] == (project, number) and not self._locks[key].locked()]:
            del self._locks[key]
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

    async def answer(
        self, project: str, number: int, card: str, content: dict | None = None, *, action: str = "accept", elicitation_id: str | None = None,
    ) -> bool:
        """Deliver the user's answer to a pending question of `card` (the current one unless `elicitation_id` names
        another) and clear it; the next queued question, if any, becomes the current one.

        AskUserQuestion: `content` maps every question text to a label or free text (a list when multiSelect).
        Other elicitations (tool approvals): `action` accept (Allow) or decline (Deny), no content.
        Returns False when Omnigent no longer had the elicitation (answered elsewhere or expired).
        """
        if action not in ACTIONS:
            raise EngineError(f"Invalid action {action!r}; expected one of {', '.join(ACTIONS)}")
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        pending = await asyncio.to_thread(_pending_questions, vault, card)
        question = next((q for q in pending if elicitation_id in (None, q["elicitation_id"])), None)
        if question is None:
            raise EngineError(f"{card} has no pending question" + (f" {elicitation_id}" if elicitation_id else ""))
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
            pending = _pending_questions(vault, card)
            if elicitation_id not in [q["elicitation_id"] for q in pending]:
                return False
            _set_questions(vault, card, [q for q in pending if q["elicitation_id"] != elicitation_id])
            return True

    async def _drop_stale_questions(self, vault: PlanVault, card: str, snapshot: dict | None, known: list[dict]) -> None:
        """Clear the questions Omnigent no longer has (resolved or expired while unseen, or the session is gone).

        Only `known` questions (read before the snapshot was taken) are considered: one recorded meanwhile stays.
        """
        live = {e.get("elicitation_id") for e in (snapshot or {}).get("pending_elicitations") or [] if isinstance(e, dict)}
        for question in known:
            if question["elicitation_id"] not in live and await asyncio.to_thread(self._clear_question, vault, card, question["elicitation_id"]):
                self._publish("question_resolved", vault.project, vault.number, card, question["session_id"], elicitation_id=question["elicitation_id"])

    def _owner(self, session_id: str) -> Owner | None:
        owners = self.owners(session_id)
        if not owners:
            log.warning("Session %s is not responsible for any Plan or card; ignoring its elicitation", session_id)
        return owners[0] if owners else None

    @staticmethod
    def _current_owner(vault: PlanVault, owner: Owner, session_id: str) -> bool:
        """The files confirm the session is still responsible (the current evaluator, the generator, the document's)."""
        if owner.role == EVALUATOR_ROLE:
            return vault.read_card(owner.card).current_evaluator == session_id
        if owner.role == GENERATOR_ROLE:
            return vault.read_card(owner.card).generator_session_id == session_id
        document = _document(vault, _label(owner))
        return document is not None and document.session_id == session_id

    async def _on_elicitation(self, session_id: str, elicitation: dict) -> None:
        """Record the full question on the card (`attention: question`, unless blocked), notify and publish; once
        per elicitation. A question asked while another one is pending waits in the queue."""
        owner = self._owner(session_id)
        if owner is None:
            return
        card, question = _label(owner), {"session_id": session_id, **elicitation}

        def record() -> bool:
            with VAULT_LOCK:
                vault = self.registry.plan_vault(owner.project, owner.plan)
                if not self._current_owner(vault, owner, session_id):
                    log.info("%s: ignoring a question from %s, no longer its session", owner.target, session_id)
                    return False
                pending = _pending_questions(vault, card)
                if question["elicitation_id"] in [q["elicitation_id"] for q in pending]:
                    return False  # already recorded (e.g. before a restart)
                _set_questions(vault, card, [*pending, question])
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

    # --- Startup and tick reconciliation of cards --------------------------------

    async def _reconcile_card(self, row: dict, attempt: int = 1) -> None:
        key = (row["project"], row["plan_number"], row["id"])
        if key in self._starting:
            return
        vault = self.registry.plan_vault(key[0], key[1])
        card = await asyncio.to_thread(vault.read_card, key[2])
        column = card.column
        if column not in ACTIVE_COLUMNS or card.attention == "blocked" or card.awaiting_slot:
            return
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
        await self._drop_stale_questions(vault, key[2], snapshot, _pending_of(card))
        if snapshot and not (executing and card.pending_message) and await self._briefed(session, snapshot, session in card.briefed_sessions):
            self.watcher.watch(session)
            if key not in self._timers:
                self._arm(key, column)
            await self._record_snapshot_questions(session, snapshot)
            return
        if snapshot:
            log.info("%s PLAN-%03d %s has a message its %s session never received; delivering it", *key, role)
        else:
            log.info("%s PLAN-%03d %s is in %s without a live session; redispatching it", *key, column)
        work = self._send_generator if executing else self._start_evaluator
        self._start_once(key, partial(self._card_job, key, partial(work, key)))

    async def _reconcile_later(self, row: dict, attempt: int, delay: float) -> None:
        await asyncio.sleep(delay)
        await self._guarded(f"re-checking {row['id']}", partial(self._reconcile_card, row, attempt))

    def _publish_done_plans(self, cards: list[dict]) -> None:
        """Publish each execution Plan whose cards are all Done (a Plan with `PR.md` returns at once)."""
        for plan in self.registry.index.plans():
            own = [c for c in cards if (c["project"], c["plan_number"]) == (plan["project"], plan["number"])]
            if plan["stage"] == "execution" and own and all(c["column"] == "done" for c in own) and (plan["project"], plan["number"]) not in self._rejected:
                self._start_once((plan["project"], plan["number"], "PR"), partial(self._publish_plan, plan["project"], plan["number"]))

    async def _settle_owed(self) -> None:
        """Deliver what transitions still owe (cut short by a stop or a failure): emails, commits and interrupts.

        Each one is a background job of its own: one stuck card never delays the reconciliation of the others.
        """
        for plan in self.registry.index.plans():
            if plan["owed"] and (plan["project"], plan["number"]) not in self._rejected:
                for label in (SPEC, PLAN):
                    for kind, job in (("commit", self._document_commit_job), ("email", self._document_email_job)):
                        self._start_once((plan["project"], plan["number"], label, kind), partial(self._guarded, f"{kind} {label}", partial(job, plan["project"], plan["number"], label)))
        for row in self.registry.index.cards():
            key = (row["project"], row["plan_number"], row["id"])
            if key[:2] in self._rejected:
                continue
            if row["owed"]:
                self._owe_effects(key)
            if row["interrupt_owed"]:
                self._start_once((*key, "interrupt"), partial(self._interrupt_job, key))

    def _owe_effects(self, key: CardKey) -> None:
        """Start the jobs delivering a card's owed commit and email; independent, so neither gates the other."""
        self._start_once((*key, "commit"), partial(self._guarded, f"the owed commit of {key}", partial(self._commit_job, key)))
        self._start_once((*key, "email"), partial(self._guarded, f"the owed email of {key}", partial(self._email_job, key)))

    async def _commit_job(self, key: CardKey) -> None:
        """A card's owed Done/blocked commit (`pending_effect`), compare-and-set cleared with the commit; a newer
        marker written meanwhile is committed next. A Done commit then lets the Plan be published."""
        project, number, card_id = key
        vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
        while True:
            marker = (await asyncio.to_thread(vault.read_card, card_id)).pending_effect
            if not marker:
                return
            transition = marker.partition("@")[0].partition(":")[0]

            def commit() -> None:
                vault.settle_card(card_id, None, if_value=marker)
                try:
                    git.commit_vault(vault, transition, card_id)
                except BaseException:  # also when cancelled (shutdown): still owed, the tick tries again
                    vault.settle_card(card_id, marker, if_value=None)
                    raise

            async with self._lock((project, number, "PR")):  # never pushed while this commit is in flight
                await self._git(f"The {card_id} {transition} commit", commit)
            if transition == "card_done":
                self._start_once((project, number, "PR"), partial(self._publish_plan, project, number))

    async def _email_job(self, key: CardKey) -> None:
        """A card's owed Done/blocked email (`pending_email`): retried with backoff (bounded), then given up; the marker
        is compare-and-set cleared, so a newer one written meanwhile is sent next."""
        project, number, card_id = key
        vault = self.registry.plan_vault(project, number)
        while True:
            card = await asyncio.to_thread(vault.read_card, card_id)
            marker = card.pending_email
            if not marker:
                return
            if marker.startswith("card_blocked"):
                reason = next((e.text for e in reversed(card.log) if e.kind == "blocked"), "blocked")
                make = partial(self.notifier.card_blocked, project, number, card, reason)
            else:
                make = partial(self.notifier.card_done, project, number, card)
            await self._send_email(f"The {card_id} {marker.partition('@')[0]} email", make)
            await asyncio.to_thread(vault.settle_card, card_id, None, field="pending_email", if_value=marker)

    async def _send_email(self, what: str, make: Callable) -> bool:
        """Send, retried with backoff while it fails; after the last attempt it is logged and given up."""
        attempts = self.config.session_start_attempts
        for attempt in range(1, attempts + 1):
            if await self._sent(make()):
                return True
            if attempt < attempts:
                log.warning("%s could not be sent (attempt %d of %d)", what, attempt, attempts)
                await asyncio.sleep(self._backoff(attempt))
        log.error("%s could not be sent after %d attempts; given up", what, attempts)
        return False

    async def _interrupt_job(self, key: CardKey) -> None:
        """Stop the turn of a blocked card's session, retried with backoff; until then the card keeps its slot."""
        vault = self.registry.plan_vault(key[0], key[1])
        attempts = self.config.session_start_attempts
        for attempt in range(1, attempts + 1):
            async with self._lock(key):  # short: never held across the backoff
                card = await asyncio.to_thread(vault.read_card, key[2])
                session = card.pending_interrupt
                if not session:
                    return
                try:
                    await self.client.interrupt(session)
                    done = True
                except OmnigentAPIError as error:
                    done = error.status == 404  # gone: nothing runs any more
                    failure = error
                except OmnigentError as error:
                    done, failure = False, error
                if done:
                    await asyncio.to_thread(vault.settle_card, key[2], None, field="pending_interrupt", if_value=session)
                    await self._guarded("dispatching", self.dispatch)  # its slot is free now
                    return
            log.warning("%s PLAN-%03d %s: interrupting session %s failed (attempt %d of %d): %s", *key, session, attempt, attempts, failure)
            if attempt < attempts:
                await asyncio.sleep(self._backoff(attempt))

    # --- Dispatch (Backlog -> Executing) ----------------------------------------

    @staticmethod
    def _document_waiting(plan: dict) -> tuple[str, bool, str | None] | None:
        """(label, worked on, session) of a Plan's current document, None once the Plan is in execution."""
        if plan["stage"] == "specification":
            return SPEC, plan["spec_status"] == "under_development", plan["spec_session_id"]
        if plan["stage"] == "planning":
            return PLAN, plan["plan_status"] in (None, "under_development"), plan["plan_session_id"]
        return None

    def active_sessions(self) -> int:
        """Agent slots in use (see the module docstring), from the index: worked-on documents with a session (or
        whose start is in flight), active cards not blocked nor waiting for a slot, blocked cards whose turn is still
        to be interrupted, and every unreadable vault file (a slot that cannot be proven free)."""
        count = 0
        for plan in self.registry.index.plans():
            document = self._document_waiting(plan)
            if document and document[1] and (document[2] or (plan["project"], plan["number"], document[0]) in self._starting):
                count += 1
        for c in self.registry.index.cards():
            if c["column"] in ACTIVE_COLUMNS and c["attention"] != "blocked" and not c["awaiting_slot"]:
                count += 1
            if c["interrupt_owed"]:  # a session that may still run (e.g. the evaluator of a card retried meanwhile)
                count += 1
        return count + len(self.registry.index.errors)

    def _queue(self) -> list[tuple[str, tuple]]:
        """Everything waiting for an agent slot, oldest Plan first (SPEC creation/approval time), then the Plan's
        document, then card number: documents without a session, retried cards and eligible Backlog cards."""
        plans = {(p["project"], p["number"]): p for p in self.registry.index.plans() if (p["project"], p["number"]) not in self._rejected}
        waiting = []
        for (project, number), plan in plans.items():
            document = self._document_waiting(plan)
            if document and document[1] and not document[2] and (project, number, document[0]) not in self._starting and not self._creating[project]:
                waiting.append(((plan["spec_updated_at"], project, number, ""), ("document", (project, number, document[0]))))
        cards = self.registry.index.cards()
        done = {(c["project"], c["plan_number"], c["id"]) for c in cards if c["column"] == "done"}
        for c in cards:
            plan, key = plans.get((c["project"], c["plan_number"])), (c["project"], c["plan_number"], c["id"])
            if plan is None or plan["stage"] != "execution" or key in self._starting:
                continue
            if c["awaiting_slot"] and c["column"] == "executing" and c["attention"] != "blocked":
                waiting.append(((plan["spec_updated_at"], *key), ("retry", key)))
            elif c["column"] == "backlog" and all((c["project"], c["plan_number"], d) in done for d in c["depends_on"]):
                waiting.append(((plan["spec_updated_at"], *key), ("backlog", key)))
        return [item for _, item in sorted(waiting)]

    async def dispatch(self) -> list[CardKey]:
        """Move the eligible Backlog cards to Executing, in queue order while slots remain, and start their generators.

        Serialized, and the column is written before the generator starts: no card is dispatched twice and the
        limit holds across concurrent calls. Called on PLAN approval, at startup, when a card leaves the
        active stages (Done or blocked), on Reject and on every tick. Returns the dispatched cards.
        """
        async with self._dispatch_lock:
            slots = self.config.max_concurrent_agents - self.active_sessions()
            dispatched = []
            for kind, key in self._queue():
                if slots <= 0:
                    break
                slots -= 1
                dispatched.append(key)
                if kind == "document":
                    self._start_once(key, partial(self._document_job, key))  # counted while in flight, then by its session
                    continue
                vault = self.registry.plan_vault(key[0], key[1])
                await asyncio.to_thread(vault.update_card, key[2], _set(column="executing", awaiting_slot=False))
                self._publish("card_dispatched", *key)
                self._start_once(key, partial(self._card_job, key, partial(self._send_generator, key)))
            return dispatched

    # --- Card transitions (each under the card lock) ----------------------------

    def _lock(self, key: tuple) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def _card_job(self, key: CardKey, work: Callable[[], Awaitable]) -> None:
        async with self._lock(key):
            await self._guard(key, work)
        if key[:2] in self._rejected and not self._lock(key).locked():
            self._locks.pop(key, None)

    async def _guard(self, key: CardKey, work: Callable[[], Awaitable]) -> None:
        """Run a transition (card lock held); any failure that survives the retries blocks the card with its reason.
        Jobs of a rejected Plan stop quietly."""
        try:
            await work()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if key[:2] in self._rejected or isinstance(error, PlanRejected):
                return
            reason = str(error) if isinstance(error, (OmnigentError, GitError)) else f"{type(error).__name__}: {error}"
            log.warning("%s PLAN-%03d %s: %s", *key, reason, exc_info=not isinstance(error, (OmnigentError, GitError)))
            try:
                await self._block(key, reason)
            except Exception:
                log.exception("%s PLAN-%03d %s: blocking the card failed; the tick reconciles it", *key)

    async def _send_generator(self, key: CardKey) -> None:
        """Deliver the card's `pending_message` to its generator session (then clear it). A session that never got
        its first message gets the full context first; without a live session, a new one replaces it."""
        project, number, card_id = key
        vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
        card = await asyncio.to_thread(vault.read_card, card_id)
        if card.column != "executing" or card.attention == "blocked" or card.awaiting_slot:
            log.info("%s PLAN-%03d %s is no longer executing (%s, %s); its generator is left alone", *key, card.column, card.attention)
            return
        worktree = await self._git(f"Creating the {card_id} worktree", git.create_card_worktree, number, card_id)
        session, text = card.generator_session_id, card.pending_message
        snapshot = session and await self._retrying(f"Checking session {session}", partial(self._live, session, worktree))
        if not snapshot:
            await self._archive(session)
            session = await self._start_session(project, number, agents.GENERATOR, worktree, f"{project} {vault.id} {card_id}: {card.title}")
            # Written before the first message: the agent's MCP calls are authorized from the files.
            await asyncio.to_thread(vault.update_card, card_id, _set(generator_session_id=session, branch=card_branch(number, card_id)))
            snapshot = {}
        self.watcher.watch(session)
        briefed = await self._briefed(session, snapshot, session in card.briefed_sessions)
        if not briefed:
            first = await asyncio.to_thread(generator_message, self._project(project), vault, card_id, worktree)
            await self._retrying(f"Briefing generator {session}", partial(self.client.send_message, session, first + (f"\n{text}" if text else "")))
        elif text:
            await self._retrying(f"Sending instructions to generator {session}", partial(self.client.send_message, session, text))
        if not briefed or text:
            await asyncio.to_thread(vault.update_card, card_id, partial(_delivered, session, text))
        if not briefed:
            self._publish("card_assigned", project, number, card_id, session, role=GENERATOR_ROLE)
        self._arm(key, "executing")

    async def _start_evaluator(self, key: CardKey) -> None:
        """Brief the current review's evaluator: a live one that never got its first message, else a new session,
        appended to `evaluator_session_ids` before its first message (a gone current one is archived)."""
        project, number, card_id = key
        vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
        card = await asyncio.to_thread(vault.read_card, card_id)
        if card.column != "reviewing" or card.attention == "blocked" or _verdict_recorded(card):
            log.info("%s PLAN-%03d %s no longer waits for an evaluator (%s, %s)", *key, card.column, card.attention)
            return
        worktree = await self._git(f"Creating the {card_id} worktree", git.create_card_worktree, number, card_id)
        session = card.current_evaluator
        snapshot = session and await self._retrying(f"Checking session {session}", partial(self._live, session, worktree))
        if not snapshot:
            await self._archive(session)
            title = f"{project} {vault.id} {card_id} review {len(card.evaluator_session_ids) + 1}: {card.title}"
            session = await self._start_session(project, number, agents.EVALUATOR, worktree, title)
            for previous in card.evaluator_session_ids:
                self.watcher.unwatch(previous)
            await asyncio.to_thread(vault.update_card, card_id, lambda c: c.evaluator_session_ids.append(session))
            snapshot = {}
        self.watcher.watch(session)
        if not await self._briefed(session, snapshot, session in card.briefed_sessions):
            message = await asyncio.to_thread(evaluator_message, self._project(project), vault, card_id, worktree)
            await self._retrying(f"Briefing evaluator {session}", partial(self.client.send_message, session, message))
            await asyncio.to_thread(vault.update_card, card_id, partial(_delivered, session, None))
            self._publish("card_assigned", project, number, card_id, session, role=EVALUATOR_ROLE)
        self._arm(key, "reviewing")

    async def _on_turn_end(self, session_id: str) -> None:
        """An agent turn ended: hand it to the card (or planner) transition, once per final message."""
        owner = next((o for o in self.owners(session_id) if o.role in (GENERATOR_ROLE, EVALUATOR_ROLE, PLANNER_ROLE)), None)
        if owner is None:
            return
        problem = PROBLEMS.get(owner.role, lambda text: None)
        turn = _turn_end(await self.client.get_session(session_id), problem)
        if turn is None or self._handled.get(session_id) == turn.key or (session_id, turn.key) in self._inflight:
            return
        self._inflight.add((session_id, turn.key))
        key = (owner.project, owner.plan, owner.card or PLAN)
        if owner.role == PLANNER_ROLE:
            handler, run = self._planner_turn_end, self._document_turn_job
        else:
            handler, run = (self._generator_done if owner.role == GENERATOR_ROLE else self._evaluator_done), self._card_job
        # Outside the watcher task: the transition may unwatch this very session.
        self._spawn(run(key, partial(self._turn_ended, key, session_id, turn.key, problem, handler)))

    async def _document_turn_job(self, key: CardKey, work: Callable[[], Awaitable]) -> None:
        async with self._lock(key):
            await self._guarded(f"the {key} turn end", work)

    async def _turn_ended(self, key: CardKey, session: str, item: str, problem, handler) -> None:
        """Lock held: apply the turn only if its last message is still the session's latest (nothing was sent since).

        The message counts as handled only once applied (or found stale): after a failure the next trigger or
        tick tries again.
        """
        try:
            try:
                turn = _turn_end(await self.client.get_session(session), problem)
            except OmnigentError as error:
                log.warning("%s PLAN-%03d %s: reading session %s failed; its turn end is checked again: %s", *key, session, error)
                return
            if turn is not None and turn.key == item:
                await handler(key, session, turn)
            self._handled[session] = item
        finally:
            self._inflight.discard((session, item))

    def _diverged(self, key: CardKey, role: str, divergences: list[str]) -> None:
        for divergence in divergences:
            log.warning("%s PLAN-%03d %s: %s final JSON diverges from the MCP calls (%s); the final JSON prevails", *key, role, divergence)

    async def _not_final(self, key: CardKey, card: Card, session: str, role: str, turn: TurnEnd, problem: str) -> None:
        """A turn without a valid final JSON: re-prompt (bounded, counted in the vault), then block; a chat answer is
        left alone."""
        stage = "Executing" if role == GENERATOR_ROLE else "Reviewing"
        if not turn.awaited:
            log.info("%s PLAN-%03d %s: the %s answered a chat; the card stays in %s", *key, role, stage)
            return
        if card.reprompts >= MAX_REPROMPTS:
            await self._block(key, f"The {role} ended {card.reprompts + 1} turns without the required final JSON: {problem}.")
            return
        log.info("%s PLAN-%03d %s: the %s turn ended without a valid final JSON (%s); asking for it again", *key, role, problem)
        await self._retrying(f"Re-prompting {role} {session}", partial(self.client.send_message, session, reprompt_message(key[2], role, problem)))
        await asyncio.to_thread(self.registry.plan_vault(key[0], key[1]).update_card, key[2], _set(reprompts=card.reprompts + 1))

    async def _generator_done(self, key: CardKey, session: str, turn: TurnEnd) -> None:
        project, number, card_id = key
        vault = self.registry.plan_vault(project, number)
        card = await asyncio.to_thread(vault.read_card, card_id)
        if card.column != "executing" or card.attention == "blocked" or card.generator_session_id != session:
            return
        if card.pending_message:
            log.info("%s PLAN-%03d %s: generator turn end ignored, its session has not received the pending instructions yet", *key)
            return
        problem = _generator_problem(turn.text)
        if problem is not None:
            await self._not_final(key, card, session, GENERATOR_ROLE, turn, problem)
            return
        summary = parse_final_json(turn.text)["summary"].strip()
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
            card.column, card.review_start, card.reprompts = "reviewing", len(card.evaluator_session_ids), 0
            for criterion in card.criteria:  # the new evaluation starts clean
                criterion.result = criterion.evidence = None

        await asyncio.to_thread(vault.update_card, card_id, review)
        self._diverged(key, GENERATOR_ROLE, divergences)
        self._disarm(key)
        self._publish("card_reviewing", project, number, card_id, session, divergences=divergences)
        await self._start_evaluator(key)

    async def _evaluator_done(self, key: CardKey, session: str, turn: TurnEnd) -> None:
        project, number, card_id = key
        vault = self.registry.plan_vault(project, number)
        card = await asyncio.to_thread(vault.read_card, card_id)
        if card.column != "reviewing" or card.attention == "blocked":
            return
        if session != card.current_evaluator or _verdict_recorded(card):
            log.info("%s PLAN-%03d %s: turn end of evaluator %s ignored, it is not the evaluator of the current review", *key, session)
            return
        problem = _evaluator_problem(turn.text)
        if problem is not None:
            await self._not_final(key, card, session, EVALUATOR_ROLE, turn, problem)
            return
        verdict = parse_final_json(turn.text)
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

    async def _planner_turn_end(self, key: CardKey, session: str, turn: TurnEnd) -> None:
        """The planner ended a turn without a successful plan_submit: re-prompt it (bounded), then flag the PLAN."""
        project, number, _ = key
        vault = self.registry.plan_vault(project, number)
        document = await asyncio.to_thread(vault.read_plan)
        if document is None or document.session_id != session or document.status != "under_development" or document.pending_message or not turn.awaited:
            return
        if document.reprompts >= MAX_REPROMPTS:
            log.warning("%s %s: the planner ended %d turns without a successful plan_submit", project, vault.id, document.reprompts + 1)
            self._publish("document_stalled", project, number, PLAN, session)
            return
        await self._retrying(f"Re-prompting planner {session}", partial(self.client.send_message, session, planner_reprompt_message()))
        await asyncio.to_thread(vault.settle_document, PLAN, document.reprompts + 1, field="reprompts")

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
                card.attention, card.pending_interrupt = "blocked", _running_session(card)
                card.pending_effect, card.pending_email = _owed("card_blocked"), _owed("card_blocked")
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
        card = await asyncio.to_thread(vault.read_card, card_id)
        last = card.log[-1] if card.log else None
        if card.column != "reviewing" or card.attention == "blocked" or last is None or (last.kind, last.verdict) != ("evaluator", "approved"):
            log.info("%s PLAN-%03d %s has no approved verdict to merge (%s, %s)", *key, card.column, card.attention)
            return
        merge = await self._git(f"Merging {card_id}", git.merge_card, number, card_id)
        if not merge.merged:
            reason = f"merging the card into the Plan branch conflicted in {', '.join(merge.conflicts)}"
            await self._send_back(key, "card_merge_conflict", reason, lambda card: rebase_message(vault, card, merge.conflicts))
            return
        await self._git(f"The {card_id} card_merged commit", git.commit_vault, vault, "card_merged", card_id)
        card = await asyncio.to_thread(vault.update_card, card_id, _set(column="done", pending_effect=_owed("card_done"), pending_email=_owed("card_done")))
        self._disarm(key)
        for session in filter(None, [card.generator_session_id, *card.evaluator_session_ids]):
            self.watcher.unwatch(session)
            self._handled.pop(session, None)
        self._publish("card_done", project, number, card_id, commit=merge.commit)
        # Done is written: what follows never re-enters the transition's error path (it is owed, then retried).
        self._owe_effects(key)
        self._start_once((project, number, "PR"), partial(self._publish_plan, project, number))
        await self._guarded("dispatching", self.dispatch)

    async def _block(self, key: CardKey, reason: str) -> None:
        """`attention: blocked` with the reason in the iteration log, commit, notify and dispatch (a slot is free)."""
        project, number, card_id = key
        vault = self.registry.plan_vault(project, number)
        reason = reason.strip()
        if (await asyncio.to_thread(vault.read_card, card_id)).attention == "blocked":
            log.info("%s PLAN-%03d %s is already blocked; not blocking it again (%s)", *key, reason)
            return

        def mutate(card: Card) -> None:
            card.attention, card.pending_interrupt = "blocked", _running_session(card)
            card.pending_effect, card.pending_email = _owed("card_blocked"), _owed("card_blocked")
            card.log.append(LogEntry(card.iteration, "blocked", reason))

        await self._blocked(key, await asyncio.to_thread(vault.update_card, card_id, mutate), reason)

    async def _blocked(self, key: CardKey, card: Card, reason: str) -> None:
        """After the card was written blocked (with its owed effects): stop the agent's turn, email, commit and
        dispatch (a slot is free). Retry watches the generator again."""
        project, number, card_id = key
        self._disarm(key)
        log.warning("%s PLAN-%03d %s blocked: %s", *key, reason)
        self._publish("card_blocked", project, number, card_id, reason=reason)
        # The blocked write is done: the interrupt, email and commit are owed jobs (retried), never a second block.
        if card.pending_interrupt:
            self.watcher.unwatch(card.pending_interrupt)
            self._start_once((*key, "interrupt"), partial(self._interrupt_job, key))
        self._owe_effects(key)
        await self._guarded("dispatching", self.dispatch)

    @staticmethod
    async def _sent(future) -> bool:
        """Whether a notification was actually sent (None: no channel configured, nothing to send)."""
        if future is None:
            return True
        try:
            await asyncio.wrap_future(future)
        except Exception:
            return False
        return True

    async def _publish_plan(self, project: str, number: int) -> None:
        """With every card in Done: push the Plan branch and open its PR, retried with backoff (and by the tick)."""
        attempts = self.config.session_start_attempts
        for attempt in range(1, attempts + 1):
            if await self._try_publish(project, number, attempt, attempts):
                return
            if attempt < attempts:
                await asyncio.sleep(self._backoff(attempt))

    async def _try_publish(self, project: str, number: int, attempt: int, attempts: int) -> bool:
        """One publish attempt; True unless it failed (False: retried with backoff).

        Only once every card is Done and nothing is owed any more (no `pending_effect`, no card or settle job in
        flight), so the final vault commits are pushed. A Plan with a recorded PR (`PR.md`) is never published again;
        its branch is pushed again when later commits are not on `origin` yet.
        """
        async with self._lock((project, number, "PR")):
            if (project, number) in self._rejected:
                return True
            vault, git = self.registry.plan_vault(project, number), self.registry.gits[project]
            cards = await asyncio.to_thread(vault.list_cards)
            if not cards or any(card.column != "done" for card in cards):
                return True
            documents = [await asyncio.to_thread(_document, vault, label) for label in (SPEC, PLAN)]
            # Owed commits are made under this same lock: none can be in flight here.
            if any(card.pending_effect for card in cards) or any(d is not None and d.pending_effect for d in documents):
                return True  # published once the owed commits are made (their settle job starts the publish again)
            if await asyncio.to_thread(vault.pull_request):
                if not await asyncio.to_thread(git.plan_unpushed, number):
                    return True
                try:
                    await asyncio.to_thread(git.push_plan, number)
                except GitError as error:
                    log.error("%s %s: pushing the Plan's later commits failed (attempt %d of %d): %s", project, vault.id, attempt, attempts, error)
                    return False
                log.info("%s %s: pushed the Plan's later commits", project, vault.id)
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
        """Block the card when it is still in `column` after `timeout`; a pending question to the user re-arms it
        (a question Omnigent no longer has is cleared by the tick)."""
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
        """Retry a blocked card: `iteration` 0, back to Executing with the retry message (and the optional
        instructions) owed to its generator session, delivered in the background.

        `attention` becomes `question` when a question is still pending (the stage timeout then waits for the user).
        The card needs a free agent slot (unless its interrupted session still holds one); without one it waits for
        the dispatcher, oldest Plan first. Owed blocked effects are still delivered by their own job.
        """
        self._project(project)
        vault = self.registry.plan_vault(project, number)
        key = (project, number, card)
        async with self._lock(key):
            current = await asyncio.to_thread(vault.read_card, card)
            if current.attention != "blocked":
                raise EngineError(f"{card} is not blocked; Retry applies only to a blocked card")
            message = retry_message(current, instructions)
            async with self._dispatch_lock:
                # Resuming the very session whose interrupt is owed reuses its slot (no interrupt needed any more);
                # another one (e.g. the evaluator) stays owed, keeps its slot, and the generator needs a slot of its own.
                resumed = current.pending_interrupt is not None and current.pending_interrupt == current.generator_session_id
                free = resumed or self.config.max_concurrent_agents - self.active_sessions() > 0
                attention = "question" if current.question else "none"
                interrupt = None if resumed else current.pending_interrupt
                fields = dict(iteration=0, attention=attention, column="executing", pending_message=message, awaiting_slot=not free, pending_interrupt=interrupt)
                await asyncio.to_thread(vault.update_card, card, _set(**fields))
            self._publish("card_retried", project, number, card, instructions=instructions.strip() if instructions else None, waiting=not free)
        if free:
            self._start_once(key, partial(self._card_job, key, partial(self._send_generator, key)))
        else:
            log.info("%s PLAN-%03d %s waits for a free agent slot", *key)
