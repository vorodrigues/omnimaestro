"""Local MCP server (Streamable HTTP, JSON responses only) with the five Omnimaestro tools.

Every tool call is authorized against the calling Omnigent session (`X-Omnimaestro-Session`, trusted
for local use) and writes only through the vault layer; invalid calls change no file.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from importlib.metadata import version
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from omnimaestro.agents import MCP_PATH, MCP_SERVER, SESSION_HEADER
from omnimaestro.events import Event, EventBus
from omnimaestro.registry import Registry
from omnimaestro.vault import _LOCK as VAULT_LOCK  # makes the ownership check and the write atomic
from omnimaestro.vault import RESULTS, Card, LogEntry, PlanValidationError, PlanVault, VaultError

# Handshake-era versions served through `initialize`, newest first. Modern clients probe `server/discover`
# first and fall back to `initialize` on "method not found".
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

SPECIFIER, PLANNER, GENERATOR, EVALUATOR = "specifier", "planner", "generator", "evaluator"


def _tool(name: str, description: str, **properties: dict) -> dict:
    schema = {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}
    return {"name": name, "description": description, "inputSchema": schema}


def _string(description: str, **extra) -> dict:
    return {"type": "string", "description": description, **extra}


TOOLS = [
    _tool(
        "spec_submit",
        "Store the complete SPEC (Markdown, no YAML frontmatter) of your Plan and send it to the user for review.",
        content=_string("The complete SPEC in Markdown."),
    ),
    _tool(
        "plan_submit",
        "Validate and store the complete PLAN (Markdown, no YAML frontmatter) of your Plan and send it to the user for review. "
        "When the structure is invalid, nothing is stored and the result lists every validation error.",
        content=_string("The complete PLAN in Markdown."),
    ),
    _tool(
        "card_check_task",
        "Mark a task of your card as done.",
        card_id=_string("Your card id, CARD-<kk>."),
        task_id=_string("Task id, T<n>."),
    ),
    _tool(
        "card_set_criterion",
        "Record the result and the evidence of one success criterion of the card you are evaluating.",
        card_id=_string("The card id, CARD-<kk>."),
        criterion_id=_string("Criterion id, C<n>."),
        result=_string("passed or failed.", enum=list(RESULTS)),
        evidence=_string("What was checked and what was observed; when failed, what is wrong and how to fix it."),
    ),
    _tool(
        "card_submit",
        "Signal that the execution of your card is finished.",
        card_id=_string("Your card id, CARD-<kk>."),
        summary=_string("One line per deliverable: files, commands and results, evidence per success criterion."),
    ),
]
# Tool -> (role of the only session allowed to call it, kind of the event published on success).
TOOL_RULES = {
    "spec_submit": (SPECIFIER, "spec_submitted"),
    "plan_submit": (PLANNER, "plan_submitted"),
    "card_check_task": (GENERATOR, "task_checked"),
    "card_set_criterion": (EVALUATOR, "criterion_set"),
    "card_submit": (GENERATOR, "card_submitted"),
}


class ToolError(Exception):
    """Rejected tool call; the message goes back to the agent as an error result."""


@dataclass(frozen=True)
class Owner:
    """What a session is responsible for: a Plan's SPEC/PLAN, or a card as its generator or current evaluator."""

    role: str
    project: str
    plan: int
    card: str | None = None

    @property
    def target(self) -> str:
        return f"{self.project} PLAN-{self.plan:03d}" + (f" {self.card}" if self.card else "")


def _text_result(text: str, *, error: bool = False, **extra) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error, **extra}


class OmnimaestroTools:
    def __init__(self, registry: Registry, events: EventBus):
        self.registry = registry
        self.events = events
        # With the reconciliation engine running, every tool call goes to its inbox (`Engine.tool_call`) instead of `call`.
        self.route = None

    def owners(self, session_id: str) -> list[Owner]:
        """Located through the index; the files are checked again before any write."""
        index = self.registry.index
        found = []
        for plan in index.plans():
            for role, column in ((SPECIFIER, "spec_session_id"), (PLANNER, "plan_session_id")):
                if plan[column] == session_id:
                    found.append(Owner(role, plan["project"], plan["number"]))
        for card in index.cards():
            if card["generator_session_id"] == session_id:
                found.append(Owner(GENERATOR, card["project"], card["plan_number"], card["id"]))
            if card["evaluator_session_ids"] and card["evaluator_session_ids"][-1] == session_id:
                found.append(Owner(EVALUATOR, card["project"], card["plan_number"], card["id"]))
        return found

    def _owner(self, session_id: str | None, role: str, card_id: str | None) -> Owner:
        if not session_id:
            raise ToolError(f"Missing {SESSION_HEADER} header: the calling session is unknown")
        owners = self.owners(session_id)
        if not owners:
            raise ToolError(f"Unknown session {session_id}: it is not responsible for any Plan or card")
        mine = [owner for owner in owners if owner.role == role]
        if not mine:
            roles = ", ".join(f"{owner.role} of {owner.target}" for owner in owners)
            raise ToolError(f"Session {session_id} has no {role} role; it is the {roles}")
        if card_id is None:
            return mine[0]
        for owner in mine:
            if owner.card == card_id:
                return owner
        raise ToolError(f"Session {session_id} is the {role} of {', '.join(owner.target for owner in mine)}, not of {card_id}")

    @staticmethod
    def _check_files(vault: PlanVault, owner: Owner, session_id: str) -> None:
        """The index only locates the target: authorization follows the files."""
        if owner.role == SPECIFIER:
            current = vault.read_spec().session_id
        elif owner.role == PLANNER:
            current = getattr(vault.read_plan(), "session_id", None)
        else:
            card = vault.read_card(owner.card)
            current = card.generator_session_id if owner.role == GENERATOR else card.current_evaluator
        if current != session_id:
            raise ToolError(f"Session {session_id} is no longer the {owner.role} of {owner.target}")
        # Generator tools only while executing, evaluator tools only while reviewing.
        column = {GENERATOR: "executing", EVALUATOR: "reviewing"}.get(owner.role)
        if column is not None and card.column != column:
            raise ToolError(f"{owner.target} is in {card.column}; the {owner.role} tools are accepted only while the card is in {column}")

    def call(self, session_id: str | None, name: str, arguments: dict) -> dict:
        """Run one tool call and return its MCP CallToolResult; rejected calls change no file and publish nothing."""
        try:
            args = self._arguments(name, arguments)
            owner = self._owner(session_id, TOOL_RULES[name][0], args.get("card_id"))
            with VAULT_LOCK:
                vault = self.registry.plan_vault(owner.project, owner.plan)
                self._check_files(vault, owner, session_id)
                text, data = getattr(self, f"_{name}")(vault, **args)
        except PlanValidationError as invalid:
            text = "The PLAN is invalid and was not stored. Fix every error below and submit the complete PLAN again:\n"
            return _text_result(text + "\n".join(f"- {e}" for e in invalid.errors), error=True, structuredContent={"errors": invalid.errors})
        except (ToolError, VaultError) as rejected:
            return _text_result(str(rejected), error=True)
        self.events.publish(Event(TOOL_RULES[name][1], owner.project, owner.plan, owner.card, session_id, data))
        return _text_result(text)

    @staticmethod
    def _arguments(name: str, arguments: dict) -> dict:
        schema = next(tool["inputSchema"] for tool in TOOLS if tool["name"] == name)
        unexpected = sorted(set(arguments) - set(schema["properties"]))
        if unexpected:
            raise ToolError(f"Unexpected argument(s) {', '.join(unexpected)}; {name} takes {', '.join(schema['required'])}")
        for arg in schema["required"]:
            if not isinstance(arguments.get(arg), str) or not arguments[arg].strip():
                raise ToolError(f"Argument {arg} is required and must be a non-empty string")
        return arguments

    # --- Tools: each returns (result text, event data) ---------------------------

    def _spec_submit(self, vault: PlanVault, content: str) -> tuple[str, dict]:
        vault.write_spec(body=content, status="under_review", pending_email=f"spec_submitted:{secrets.token_hex(4)}")  # owed until sent
        return f"SPEC stored for {vault.id}; it is now under review by the user.", {}

    def _plan_submit(self, vault: PlanVault, content: str) -> tuple[str, dict]:
        vault.write_plan(body=content, status="under_review", pending_email=f"plan_submitted:{secrets.token_hex(4)}")
        return f"PLAN stored for {vault.id}; it is now under review by the user.", {}

    def _card_check_task(self, vault: PlanVault, card_id: str, task_id: str) -> tuple[str, dict]:
        vault.check_task(card_id, task_id)
        return f"{card_id} {task_id} marked as done.", {"task_id": task_id}

    def _card_set_criterion(self, vault: PlanVault, card_id: str, criterion_id: str, result: str, evidence: str) -> tuple[str, dict]:
        vault.set_criterion(card_id, criterion_id, result, evidence)
        return f"{card_id} {criterion_id} recorded as {result}.", {"criterion_id": criterion_id, "result": result}

    def _card_submit(self, vault: PlanVault, card_id: str, summary: str) -> tuple[str, dict]:
        def record(card: Card) -> None:
            # One generator summary per iteration: a resubmission replaces the latest one.
            entry = LogEntry(card.iteration, "generator", summary.strip())
            last = card.log[-1] if card.log else None
            if last is not None and last.kind == "generator" and last.iteration == card.iteration:
                card.log[-1] = entry
            else:
                card.log.append(entry)

        card = vault.update_card(card_id, record)
        return f"{card_id} execution submitted; Omnimaestro moves the card on from your final JSON.", {"summary": summary.strip(), "iteration": card.iteration}


def _rpc(message_id, *, result=None, error: tuple[int, str] | None = None, status: int = 200) -> JSONResponse:
    body = {"jsonrpc": "2.0", "id": message_id}
    body.update({"error": {"code": error[0], "message": error[1]}} if error else {"result": result})
    return JSONResponse(body, status_code=status)


def mcp_router(tools: OmnimaestroTools) -> APIRouter:
    router = APIRouter()
    server_info = {"name": MCP_SERVER, "version": version("omnimaestro")}

    @router.post(MCP_PATH, include_in_schema=False)
    async def post(request: Request) -> Response:
        # DNS-rebinding protection: browsers send Origin; only local pages may call.
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).hostname not in LOCAL_HOSTS:
            return Response(status_code=403)
        try:
            message = json.loads(await request.body())
        except ValueError:
            return _rpc(None, error=(PARSE_ERROR, "Parse error"), status=400)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _rpc(None, error=(INVALID_REQUEST, "Invalid request: expected one JSON-RPC 2.0 message"), status=400)
        if "method" not in message or "id" not in message:
            return Response(status_code=202)  # notification (e.g. notifications/initialized) or client response
        message_id, method, params = message["id"], message["method"], message.get("params") or {}
        if not isinstance(params, dict):
            return _rpc(message_id, error=(INVALID_PARAMS, "params must be an object"))

        if method == "initialize":
            requested = params.get("protocolVersion")
            protocol = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return _rpc(message_id, result={"protocolVersion": protocol, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": server_info})
        if method == "ping":
            return _rpc(message_id, result={})
        if method == "tools/list":
            return _rpc(message_id, result={"tools": TOOLS})
        if method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments") or {}
            if name not in TOOL_RULES:
                return _rpc(message_id, error=(INVALID_PARAMS, f"Unknown tool: {name}"))
            if not isinstance(arguments, dict):
                return _rpc(message_id, error=(INVALID_PARAMS, "arguments must be an object"))
            if tools.route is not None:
                result = await tools.route(request.headers.get(SESSION_HEADER), name, arguments)
            else:
                result = await run_in_threadpool(tools.call, request.headers.get(SESSION_HEADER), name, arguments)
            return _rpc(message_id, result=result)
        return _rpc(message_id, error=(METHOD_NOT_FOUND, f"Method not found: {method}"))

    @router.get(MCP_PATH, include_in_schema=False)
    @router.delete(MCP_PATH, include_in_schema=False)
    async def not_allowed() -> Response:
        # Stateless server: no server-initiated SSE stream and no session to terminate.
        return Response(status_code=405, headers={"Allow": "POST"})

    return router
