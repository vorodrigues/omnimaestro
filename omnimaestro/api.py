"""HTTP API of the UI (SPEC-1 "UI"): the board query with its filters, the user actions, the live updates, and the
chat and terminal of each card's current session, proxied from Omnigent.

Reads go through the index (which Plans exist, the active window) and the files (the item details). Actions go to the
engine and return once it has validated and written the intent, before any delivery to an agent. Every EventBus event
is relayed to the subscribers of `/api/events`, with the Plan as its files say after the change; the five notifiable
ones (SPEC-3 "Notificações locais", the events that also owe an email) carry `notification: {project, plan, item, type}`.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

import websockets
from fastapi import APIRouter, HTTPException, Request, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from omnimaestro.core import EngineError
from omnimaestro.core.authority import REJECTING
from omnimaestro.core.cards import retry_to
from omnimaestro.events import Event
from omnimaestro.gitops import UNPUSHED, GitError, clone_project, create_project
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import OmnigentClient
from omnimaestro.plan_parser import PlanValidationError
from omnimaestro.pr_state import pull_request_view
from omnimaestro.vault import Card, Document, FrozenFileError, PlanVault, VaultError, init_project_vault

DEFAULT_WINDOW = "1d"
WINDOW_RE = re.compile(r"^\s*(\d+)\s*(h|hours?|d|days?)\s*$", re.IGNORECASE)
PLAN_NUMBER_RE = re.compile(r"^\s*(?:PLAN-)?(\d+)\s*$", re.IGNORECASE)
CARD_ID_RE = re.compile(r"^(SPEC|PLAN|CARD-\d{2})$")
HEARTBEAT = 15.0  # seconds between keep-alive comments on an idle event stream
MAIN_TERMINAL = "terminal_claude_main"
DOCUMENT_EVENTS = {"spec_submitted": "SPEC", "plan_submitted": "PLAN"}
# The notifiable events (the ones that owe an email, with or without email configured) and their `type`.
NOTIFIABLE = {"spec_submitted": "submitted", "plan_submitted": "submitted", "question_asked": "question", "card_done": "done",
              "card_blocked": "blocked", "plan_blocked": "plan_blocked"}
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


# --- Request bodies -----------------------------------------------------------------


class NewProject(BaseModel):
    name: str
    remote: str = ""
    mode: Literal["create", "clone"] = "create"  # create: `git init` + remote; clone: from the remote URL


class NewPlan(BaseModel):
    title: str
    description: str


class Approval(BaseModel):
    expected_updated_at: str  # the document version the user saw (its `updated_at`)
    edits: str | None = None  # the edited document; empty or null = no edits


class Regeneration(Approval):
    instructions: str = ""


class Answer(BaseModel):
    content: dict | None = None  # question text -> label or free text (a list when multiSelect)
    action: Literal["accept", "decline", "cancel"] = "accept"
    elicitation_id: str | None = None  # default: the current question


class Rejection(BaseModel):
    revision: int | None = None  # the revision the user rejects (default: the latest)


class Revise(BaseModel):
    feedback: str = ""  # the PR feedback, prefilled from GET …/pr-feedback and editable
    instructions: str = ""


class Retry(BaseModel):
    instructions: str | None = None


class ChatMessage(BaseModel):
    text: str


# --- Board --------------------------------------------------------------------------


def parse_window(text: str) -> timedelta:
    """`<n>h` or `<n>d` (also `<n> hours`, `<n> days`), n >= 1."""
    match = WINDOW_RE.match(text)
    if not match or int(match[1]) < 1:
        raise HTTPException(422, f"Invalid active window {text!r}; expected hours (`12h`) or days (`1d`)")
    count = int(match[1])
    return timedelta(hours=count) if match[2][0].lower() == "h" else timedelta(days=count)


def _active(updated_at: str | None, cutoff: datetime) -> bool:
    try:
        return datetime.fromisoformat(updated_at) >= cutoff
    except (TypeError, ValueError):
        return False


def _questions(item: Document | Card) -> list[dict]:
    return [q for q in [item.question, *item.queued_questions] if q]


def current_session(label: str, item: Document | Card) -> tuple[str | None, str]:
    """The session the card's chat and terminal show (as the engine's chat targets it) and its role."""
    if isinstance(item, Document):
        return item.session_id, "specifier" if label == "SPEC" else "planner"
    if item.column == "reviewing":
        return item.current_evaluator, "evaluator"
    return item.generator_session_id, "generator"


def _item(state, project: str, number: int, label: str, item: Document | Card, cutoff: datetime, revision: int | None = None) -> dict:
    """`revision`: a document's (SPEC/PLAN of the latest revision unless given)."""
    session, role = current_session(label, item)
    if isinstance(item, Document):
        column, blocked = ("specification" if label == "SPEC" else "planning"), item.blocked_reason
        extra = {"kind": label.lower(), "title": label, "status": item.status, "session_ids": [s for s in [item.session_id] if s], "alerts": item.alerts, "revision": revision}
        highlight, awaiting = item.attention != "none" or item.status == "under_review", bool(item.held_answers)
    else:
        column = item.column
        blocked = next((e.text for e in reversed(item.log) if e.kind == "blocked"), None) if item.attention == "blocked" else None
        extra = {
            "kind": "card", "title": item.title, "status": None, "depends_on": item.depends_on, "iteration": item.iteration, "branch": item.branch, "revision": item.revision,
            "session_ids": [s for s in [item.generator_session_id, *item.evaluator_session_ids] if s],
            "generator_session_id": item.generator_session_id, "evaluator_session_ids": item.evaluator_session_ids,
            "alerts": item.alerts,  # e.g. an orphaned session
            **({"retry_to": retry_to(item)} if item.attention == "blocked" else {}),  # where Retry takes it
        }
        highlight, awaiting = item.attention != "none", item.awaiting_slot or bool(item.held_answers)
    return {
        "id": label, **extra, "column": column, "attention": item.attention, "highlight": highlight,
        "questions": _questions(item),
        "held_answers": [{"elicitation_id": a.elicitation_id, "question": a.question, "answered_at": a.answered_at} for a in item.held_answers],
        "awaiting_slot": awaiting, "blocked_reason": blocked,
        "updated_at": item.updated_at, "active": _active(item.updated_at, cutoff),
        "session_id": session, "role": role,
        "omnigent_url": f"{state.config.omnigent_url}/c/{session}" if session else None,
        "link": "/?" + urlencode({"project": project, "plan": f"{number:03d}", "card": label}),
    }


def plan_view(state, project: str, path: Path, cutoff: datetime, errors: dict[str, str]) -> dict | None:
    """One Plan as its files say, every item with its `active` flag; None for a Plan being rejected or unreadable
    (recorded in `errors`). An unreadable card is left out and recorded too."""
    if (path / REJECTING).exists() or not (path / "SPEC.md").is_file():
        return None
    vault = PlanVault(path, project)
    try:
        revisions = vault.revisions()
        documents = {r: (vault.read_spec(r), vault.read_plan(r)) for r in revisions}
        first, stage = documents[1][0], vault.stage()
    except VaultError as error:
        errors[str(path)] = str(error)
        return None
    current = revisions[-1]
    spec, plan = documents[current]
    items = [_item(state, project, vault.number, "SPEC", spec, cutoff, current)]
    if plan is not None:
        items.append(_item(state, project, vault.number, "PLAN", plan, cutoff, current))
    for card_path in sorted(vault.cards_dir.glob("CARD-*.md")) if vault.cards_dir.is_dir() else []:
        card_id = card_path.name[:7]
        try:
            items.append(_item(state, project, vault.number, card_id, vault.read_card(card_id), cutoff))
        except VaultError as error:
            errors[str(card_path)] = str(error)
    # Every revision with its SPEC and PLAN (the latest one's are also in `items`, as SPEC and PLAN).
    history = [
        {"revision": r, "spec": _item(state, project, vault.number, "SPEC", s, cutoff, r), "plan": p and _item(state, project, vault.number, "PLAN", p, cutoff, r)}
        for r, (s, p) in documents.items()
    ]
    in_progress = stage != "execution" or any(item["kind"] == "card" and item["column"] != "done" for item in items)
    return {
        "project": project, "number": vault.number, "id": vault.id, "slug": vault.slug, "title": first.title, "description": first.description,
        "stage": stage, "revision": current, "revisions": history,
        **_pull_request_state(state, project, vault, in_progress),
        "active": any(item["active"] for item in items), "items": items,
    }


def _pull_request_state(state, project: str, vault: PlanVault, in_progress: bool) -> dict:
    """From the latest PR record (SPEC-3-1 "Estado do PR"): `pr_state` (null until published; `open`, `refused`,
    `merged`, `closed`; `open` while a revision r >= 2 is in progress), `pr_url`, `pr_refusal` (the last merge refusal
    while `refused`: reason, kind, message, checks, comments, feedback, refused_at), `merge_blocked` (why Merge, and
    while `revise` the revision action too, is unavailable for an open or refused PR, else null) and `revise` (Merge and
    the revision action are shown: open or refused, no revision in progress)."""
    pr = pull_request_view(state.registry.pr_states.history(vault), vault.revision)
    in_progress, blocked = in_progress or not pr["current"], None
    if pr["state"] in ("open", "refused"):
        if in_progress:
            blocked = "A revision is in progress"
        elif state.registry.gits[project].plan_unpushed(vault.number):
            blocked = UNPUSHED
    revise = pr["state"] in ("open", "refused") and not in_progress
    return {
        "pr_url": pr["url"], "pr_state": pr["state"], "pr_refusal": pr["refusal"], "merge_blocked": blocked, "revise": revise,
    }


def pr_feedback(refusal: dict | None, comments: list[dict] | None) -> str:
    """What the revision modal starts from (SPEC-3-1 "Ação de revision"): the last refusal's feedback, then the PR's
    current comments and reviews."""
    parts = [refusal["feedback"].rstrip("\n")] if refusal else []
    if comments:
        parts.append("\n".join(["Current comments and reviews:", *(f"- {c['author']}: {c['body']}" for c in comments)]))
    return "\n\n".join(parts) + "\n" if parts else ""


COMMENTS_UNAVAILABLE = "The pull request comments could not be loaded"


def _plan_number(text: str | None) -> int | None:
    if text is None or not text.strip():
        return None
    match = PLAN_NUMBER_RE.match(text)
    if not match:
        raise HTTPException(422, f"Invalid Plan number {text!r}")
    return int(match[1])


def board(state, *, window: str, active_projects: bool, project: str | None, active_plans: bool, plan: str | None, active_cards: bool) -> dict:
    """Projects (rows) with their Plans (sub-rows) and items. Each Active filter keeps what has at least one card
    updated within the window (SPEC and PLAN count as cards); the name filter matches part of the Project name and
    the number filter one Plan number. Unreadable files are listed in `errors`."""
    cutoff = datetime.now(timezone.utc) - parse_window(window)
    number = _plan_number(plan)
    index, errors = state.registry.index, dict(state.registry.index.errors)
    rows = []
    for name in sorted(state.registry.projects):
        if project and project.strip().lower() not in name.lower():
            continue
        cards = {}
        for card in index.cards(name):
            cards.setdefault(card["plan_number"], []).append(card)
        plans, project_active = [], False
        for row in index.plans(name):
            if (Path(row["path"]) / REJECTING).exists():
                continue
            stamps = [row["spec_updated_at"], row["plan_updated_at"], *(card["updated_at"] for card in cards.get(row["number"], []))]
            active = any(_active(stamp, cutoff) for stamp in stamps)
            project_active = project_active or active
            if (number is None or row["number"] == number) and (active or not active_plans):
                plans.append(row["path"])
        if active_projects and not project_active:
            continue
        views = []
        for path in plans:
            view = plan_view(state, name, Path(path), cutoff, errors)
            if view is not None and (view["active"] or not active_plans):
                view["items"] = [item for item in view["items"] if item["active"] or not active_cards]
                views.append(view)
        rows.append({"name": name, "active": project_active, "plans": views})
    engine = getattr(state, "engine", None)  # set by the lifespan
    return {
        "window": window, "now": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "agents": {"in_use": engine.active_sessions() if engine is not None else None, "max": state.config.max_concurrent_agents},
        "projects": rows, "errors": [{"path": path, "error": error} for path, error in sorted(errors.items())],
    }


# --- Helpers ------------------------------------------------------------------------


def _engine(state):
    engine = getattr(state, "engine", None)
    if engine is None:
        raise HTTPException(503, "The engine is not running (no Omnigent connection)")
    return engine


def _project(state, name: str) -> None:
    if name not in state.registry.projects:
        raise HTTPException(404, f"Unknown Project {name!r}")


def _revisable(state, project: str, number: int) -> dict:
    """The Plan's PR, when the PR is open or refused and no revision is in progress (409 otherwise)."""
    _project(state, project)
    try:
        vault = state.registry.plan_vault(project, number)
    except VaultError as error:
        raise HTTPException(404, str(error)) from None
    pr = pull_request_view(state.registry.pr_states.history(vault), vault.revision)
    if pr["state"] not in ("open", "refused"):
        raise HTTPException(409, f"{project} PLAN-{number:03d}: its pull request is {pr['state'] or 'not open yet'}; no revision can be created")
    if not pr["current"]:
        raise HTTPException(409, f"{project} PLAN-{number:03d}: a revision is in progress")
    return pr


def _card_id(card: str) -> str:
    if not CARD_ID_RE.match(card):
        raise HTTPException(404, f"Unknown card {card!r}; expected SPEC, PLAN or CARD-<kk>")
    return card


def _read(state, project: str, number: int, card: str, revision: int | None = None) -> tuple[PlanVault, Document | Card]:
    """The card; SPEC and PLAN of `revision` (default: the latest)."""
    _project(state, project)
    _card_id(card)
    try:
        vault = state.registry.plan_vault(project, number)
        if (vault.path / REJECTING).exists():
            raise HTTPException(404, f"{project} {vault.id} is being rejected")
        if revision is not None and card in ("SPEC", "PLAN") and revision not in vault.revisions():
            raise HTTPException(404, f"{project} {vault.id} has no revision {revision}")
        item = vault.read_spec(revision) if card == "SPEC" else vault.read_plan(revision) if card == "PLAN" else vault.read_card(card)
    except VaultError as error:
        raise HTTPException(404, str(error)) from None
    if item is None:
        raise HTTPException(404, f"{project} {vault.id} has no PLAN yet")
    return vault, item


def detail(state, project: str, number: int, card: str, revision: int | None = None) -> dict:
    """The item as on the board, plus what the detail modal shows: the document (of `revision`, default the latest),
    or the card's tasks, criteria and log."""
    vault, item = _read(state, project, number, card, revision)
    view = _item(state, project, number, card, item, datetime.now(timezone.utc) - parse_window(DEFAULT_WINDOW), revision or vault.revision)
    if isinstance(item, Document):
        return view | {"body": item.body, "description": item.description}
    return view | {
        "description": item.description, "references": item.references,
        "tasks": [{"id": t.id, "text": t.text, "done": t.done} for t in item.tasks],
        "criteria": [{"id": c.id, "text": c.text, "result": c.result, "evidence": c.evidence} for c in item.criteria],
        "log": [{"iteration": e.iteration, "kind": e.kind, "text": e.text, "verdict": e.verdict} for e in item.log],
    }


def _session(state, project: str, number: int, card: str, revision: int | None = None) -> str:
    _, item = _read(state, project, number, card, revision)
    session, _ = current_session(card, item)
    if session is None:
        raise HTTPException(404, f"{card} has no agent session yet")
    return session


async def _act(action):
    """Await an engine action, its refusals as HTTP errors (nothing was changed)."""
    try:
        return await action
    except PlanValidationError as error:
        raise HTTPException(422, str(error)) from None
    except FrozenFileError as error:
        raise HTTPException(409, str(error)) from None
    except EngineError as error:
        raise HTTPException(409, str(error)) from None
    except VaultError as error:
        raise HTTPException(404, str(error)) from None
    except OmnigentError as error:
        raise HTTPException(502, str(error)) from None


def _sse(data, event: str | None = None) -> str:
    return (f"event: {event}\n" if event else "") + f"data: {json.dumps(data, default=str)}\n\n"


def _event_view(state, event: Event, window: timedelta) -> dict:
    """The event, with its Plan as the files say now (null once the Plan is gone or being rejected)."""
    snapshot = None
    if event.project in state.registry.projects and event.plan:
        try:
            path = state.registry.plan_vault(event.project, event.plan).path
            snapshot = plan_view(state, event.project, path, datetime.now(timezone.utc) - window, {})
        except VaultError:
            pass
    card = event.card or DOCUMENT_EVENTS.get(event.kind)  # the MCP document tools publish without a card
    notification = {"project": event.project, "plan": event.plan, "item": card, "type": NOTIFIABLE[event.kind]} if event.kind in NOTIFIABLE else None
    return {"kind": event.kind, "project": event.project, "plan": event.plan, "card": card, "session": event.session,
            "data": event.data, "snapshot": snapshot, "notification": notification}


# --- Routes -------------------------------------------------------------------------


def api_router() -> APIRouter:
    router = APIRouter(prefix="/api")
    card_path = "/projects/{project}/plans/{number}/cards/{card}"

    @router.get("/board")
    def get_board(
        request: Request, window: str = DEFAULT_WINDOW, active_projects: bool = True, project: str | None = None,
        active_plans: bool = True, plan: str | None = None, active_cards: bool = True,
    ) -> dict:
        return board(request.app.state, window=window, active_projects=active_projects, project=project,
                     active_plans=active_plans, plan=plan, active_cards=active_cards)

    @router.post("/projects", status_code=201)
    async def post_project(request: Request, body: NewProject) -> dict:
        state = request.app.state
        if body.name.strip() in state.registry.projects:
            raise HTTPException(409, f"Project {body.name.strip()!r} already exists")
        make = clone_project if body.mode == "clone" else create_project

        def new():
            created = make(state.config.root, body.name, body.remote)
            init_project_vault(created.path, state.config.vault_versioning)
            return created

        try:
            created = await asyncio.to_thread(new)
        except GitError as error:
            raise HTTPException(400, str(error)) from None
        state.registry.add_project(created)
        state.projects.append(created)
        state.events.publish(Event("project_created", created.name, 0))
        return {"name": created.name}

    @router.post("/projects/{project}/plans", status_code=201)
    async def post_plan(request: Request, project: str, body: NewPlan) -> dict:
        state = request.app.state
        _project(state, project)
        vault = await _act(_engine(state).create_plan(project, body.title, body.description))
        return plan_view(state, project, vault.path, datetime.now(timezone.utc) - parse_window(DEFAULT_WINDOW), {})

    @router.post("/projects/{project}/plans/{number}/reject", status_code=202)
    async def post_reject(request: Request, project: str, number: int, body: Rejection | None = None) -> dict:
        """Revision 1: the whole Plan (`rejecting`). A revision r >= 2 in Specification or Planning: only its documents
        and sessions (`revision` = r; the Plan stays)."""
        state = request.app.state
        _project(state, project)
        revision = await _act(_engine(state).reject(project, number, body.revision if body else None))
        if revision is not None:
            return {"project": project, "number": number, "rejecting": False, "revision": revision}
        state.events.publish(Event("plan_rejecting", project, number))
        return {"project": project, "number": number, "rejecting": True}

    @router.get("/projects/{project}/plans/{number}/pr-feedback")
    async def get_pr_feedback(request: Request, project: str, number: int) -> dict:
        """The revision modal's PR feedback: the last refusal's, then the PR's current comments and reviews (from GitHub
        now). When GitHub cannot be read, the refusal's only and `comments_error`."""
        state = request.app.state
        pr = _revisable(state, project, number)
        try:
            comments, error = await asyncio.to_thread(state.registry.gits[project].pull_request_comments, number, pr["url"]), None
        except (GitError, ValueError) as failure:
            comments, error = None, f"{COMMENTS_UNAVAILABLE}: {failure}"
        return {"project": project, "number": number, "feedback": pr_feedback(pr["refusal"], comments), "comments_error": error}

    @router.post("/projects/{project}/plans/{number}/revise", status_code=201)
    async def post_revise(request: Request, project: str, number: int, body: Revise) -> dict:
        """Create revision r = latest + 1: needs the feedback or the instructions, the PR open or refused, no revision in
        progress and nothing left to push (409 otherwise)."""
        state = request.app.state
        _revisable(state, project, number)
        revision = await _act(_engine(state).create_revision(project, number, body.feedback, body.instructions))
        return {"project": project, "number": number, "revision": revision}

    @router.post("/projects/{project}/plans/{number}/merge")
    async def post_merge(request: Request, project: str, number: int) -> dict:
        """Synchronous: the resulting PR state and, when GitHub refused the merge, the refusal with the PR feedback."""
        state = request.app.state
        _project(state, project)
        try:
            result = await _act(_engine(state).merge(project, number))
        except GitError as error:
            raise HTTPException(502, str(error)) from None
        return {"project": project, "number": number, **result}

    @router.get(card_path)
    def get_card(request: Request, project: str, number: int, card: str, revision: int | None = None) -> dict:
        return detail(request.app.state, project, number, card, revision)

    @router.post(card_path + "/approve")
    async def post_approve(request: Request, project: str, number: int, card: str, body: Approval) -> dict:
        state = request.app.state
        _read(state, project, number, card)
        await _act(_engine(state).approve(project, number, card, body.edits, expected_updated_at=body.expected_updated_at))
        return detail(state, project, number, card)

    @router.post(card_path + "/regenerate")
    async def post_regenerate(request: Request, project: str, number: int, card: str, body: Regeneration) -> dict:
        state = request.app.state
        _read(state, project, number, card)
        await _act(_engine(state).regenerate(project, number, card, body.instructions, body.edits, expected_updated_at=body.expected_updated_at))
        return detail(state, project, number, card)

    @router.post(card_path + "/answer")
    async def post_answer(request: Request, project: str, number: int, card: str, body: Answer) -> dict:
        state = request.app.state
        _read(state, project, number, card)
        await _act(_engine(state).answer(project, number, card, body.content, action=body.action, elicitation_id=body.elicitation_id))
        return detail(state, project, number, card)

    @router.post(card_path + "/retry")
    async def post_retry(request: Request, project: str, number: int, card: str, body: Retry | None = None) -> dict:
        state = request.app.state
        _read(state, project, number, card)
        await _act(_engine(state).retry(project, number, card, body.instructions if body else None))
        return detail(state, project, number, card)

    @router.post(card_path + "/chat", status_code=202)
    async def post_chat(request: Request, project: str, number: int, card: str, body: ChatMessage, revision: int | None = None) -> dict:
        state = request.app.state
        vault, _ = _read(state, project, number, card, revision)
        if revision is not None and card in ("SPEC", "PLAN") and revision != vault.revision:
            raise HTTPException(409, f"{card} of revision {revision} belongs to an earlier revision; its session takes no messages")
        return {"session_id": await _act(_engine(state).chat(project, number, card, body.text))}

    @router.get(card_path + "/chat")
    async def get_chat(request: Request, project: str, number: int, card: str, after: str | None = None, revision: int | None = None) -> dict:
        """The history of the card's current session (Omnigent items, oldest first; `after` = an item id)."""
        state = request.app.state
        session = _session(state, project, number, card, revision)
        async with OmnigentClient(state.config.omnigent_url) as client:
            items = await _act(client.list_all_items(session, after=after))
        return {"session_id": session, "items": items}

    @router.get(card_path + "/chat/stream")
    async def get_chat_stream(request: Request, project: str, number: int, card: str, revision: int | None = None) -> StreamingResponse:
        """The live Omnigent events of the card's current session (no replay: read `/chat` after `omnimaestro.ready`)."""
        state = request.app.state
        session = _session(state, project, number, card, revision)

        async def relay():
            yield _sse({"event": "omnimaestro.ready", "data": {"session_id": session}})
            async with OmnigentClient(state.config.omnigent_url) as client:
                try:
                    async for event in client.stream(session):
                        yield _sse({"event": event.event, "data": event.data})
                except OmnigentError as error:
                    yield _sse({"event": "omnimaestro.error", "data": {"detail": str(error)}})
            yield _sse({"event": "omnimaestro.end", "data": {"session_id": session}})

        return StreamingResponse(relay(), media_type="text/event-stream", headers=SSE_HEADERS)

    @router.websocket(card_path + "/terminal")
    async def terminal(websocket: WebSocket, project: str, number: int, card: str, revision: int | None = None) -> None:
        """The card's current session terminal, read-only: binary ANSI frames out; only resize messages go in."""
        state = websocket.app.state
        await websocket.accept()
        try:
            session = _session(state, project, number, card, revision)
            async with OmnigentClient(state.config.omnigent_url) as client:
                terminals = [t["id"] for t in await client.list_terminals(session)]
                if not terminals:
                    raise HTTPException(404, f"{card}: the session has no terminal")
                url = client.terminal_attach_url(session, MAIN_TERMINAL if MAIN_TERMINAL in terminals else terminals[0], read_only=True)
        except HTTPException as error:
            await websocket.close(code=4404, reason=str(error.detail)[:120])
            return
        except OmnigentError as error:
            await websocket.close(code=1011, reason=str(error)[:120])
            return
        try:
            async with websockets.connect(url, max_size=None) as upstream:
                await _pump(websocket, upstream)
        except (OSError, websockets.WebSocketException) as error:
            await websocket.close(code=1011, reason=f"Omnigent terminal: {error}"[:120])
            return
        try:
            await websocket.close()
        except RuntimeError:
            pass  # the browser already went away

    @router.get("/events")
    async def get_events(request: Request, window: str = DEFAULT_WINDOW) -> StreamingResponse:
        """Every state change, as it happens: `ready` once subscribed, then one message per EventBus event."""
        state, span = request.app.state, parse_window(window)

        async def relay():
            loop, queue = asyncio.get_running_loop(), asyncio.Queue()
            unsubscribe = state.events.subscribe(lambda event: loop.call_soon_threadsafe(queue.put_nowait, event))
            try:
                yield _sse({"kind": "ready"})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), HEARTBEAT)
                    except TimeoutError:
                        yield ": ping\n\n"
                        continue
                    yield _sse(_event_view(state, event, span))
            finally:
                unsubscribe()

        return StreamingResponse(relay(), media_type="text/event-stream", headers=SSE_HEADERS)

    return router


def _is_resize(text: str) -> bool:
    try:
        return json.loads(text).get("type") == "resize"
    except (ValueError, AttributeError):
        return False


async def _pump(websocket: WebSocket, upstream) -> None:
    """Relay until either side closes: Omnigent frames to the browser, the browser's resize messages to Omnigent."""

    async def down():
        async for frame in upstream:
            await (websocket.send_bytes(frame) if isinstance(frame, bytes) else websocket.send_text(frame))

    async def up():
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("text") and _is_resize(message["text"]):
                await upstream.send(message["text"])

    tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)  # a side that failed has closed: the relay ends either way
