"""MCP server: protocol, the five tools (file + index effects), caller validation and events."""

import asyncio
import threading
from pathlib import Path

import httpx2
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from omnimaestro.agents import MCP_PATH, SESSION_HEADER, mcp_url
from omnimaestro.app import create_app
from omnimaestro.cli import parse_config
from omnimaestro.events import Event
from omnimaestro.plan_parser import PlanValidationError, parse_plan
from omnimaestro.projects import Project
from omnimaestro.vault import PlanVault
from conftest import free_port, wait_for
from plan_samples import VALID_PLAN

TOOL_NAMES = ["spec_submit", "plan_submit", "card_check_task", "card_set_criterion", "card_submit"]


def set_fields(**fields):
    return lambda card: [setattr(card, name, value) for name, value in fields.items()]


def executing_plan(base: Path, number: int, project: str, **cards) -> PlanVault:
    plan = PlanVault.at(base, number, "executing", project)
    plan.create(session_id=f"spec-{project}-{number}")
    plan.write_spec(body="# SPEC", status="approved")
    plan.write_plan(body=VALID_PLAN, status="approved", session_id=f"plan-{project}-{number}")
    plan.create_cards()
    for card_id, fields in cards.items():
        plan.update_card(card_id.replace("_", "-"), set_fields(**fields))
    return plan


@pytest.fixture
def env(tmp_path):
    """Two Projects (no vault versioning): alpha has a Plan per stage; beta reuses alpha's card ids."""
    root = tmp_path / "root"
    alpha, beta = root / "alpha", root / "beta"
    PlanVault.at(alpha, 1, "specifying", "alpha").create(session_id="spec-1")
    planning = PlanVault.at(alpha, 2, "planning", "alpha")
    planning.create(session_id="spec-2")
    planning.write_spec(body="# SPEC", status="approved")
    planning.write_plan(session_id="plan-2")
    executing_plan(
        alpha, 3, "alpha",
        CARD_01={"column": "executing", "generator_session_id": "gen-1", "evaluator_session_ids": ["eval-1"]},  # back from a rejection
        CARD_02={"column": "reviewing", "generator_session_id": "gen-2", "evaluator_session_ids": ["eval-old", "eval-2"]},
        CARD_03={"column": "done", "generator_session_id": "gen-3"},
    )
    executing_plan(beta, 1, "beta", CARD_01={"column": "executing", "generator_session_id": "gen-b1"})

    app = create_app(parse_config(["--root", str(root), "--no-vault-versioning"]), [Project("alpha", alpha), Project("beta", beta)])
    events: list[Event] = []
    app.state.events.subscribe(events.append)
    vault = lambda project, number: app.state.registry.plan_vault(project, number)  # noqa: E731
    return app, root, events, vault


def call(app, session: str | None, name: str, arguments: dict):
    """One tools/call through the official MCP SDK client (auto mode, like Claude Code) over HTTP to the ASGI app."""

    async def run():
        headers = {SESSION_HEADER: session} if session else {}
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), headers=headers) as http:
            async with Client(streamable_http_client(f"http://127.0.0.1{MCP_PATH}", http_client=http)) as client:
                assert client.protocol_version == "2025-11-25"  # server/discover fell back to initialize
                return await client.call_tool(name, arguments)

    return asyncio.run(run())


def text(result) -> str:
    return "\n".join(item.text for item in result.content)


def snapshot(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def index_plan(app, project: str, number: int) -> dict:
    return next(row for row in app.state.index.plans(project) if row["number"] == number)


def index_card(app, project: str, number: int, card_id: str) -> dict:
    return next(row for row in app.state.index.cards(project, number) if row["id"] == card_id)


# --- Protocol -----------------------------------------------------------------


def rpc(client: TestClient, method: str, params: dict | None = None, *, id_: int | None = 1, **headers):
    message = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
    if id_ is not None:
        message["id"] = id_
    return client.post(MCP_PATH, json=message, headers={"Accept": "application/json, text/event-stream", **headers})


def test_handshake_follows_the_claude_code_sequence(env):
    app = env[0]
    client = TestClient(app)

    # Claude Code probes the modern era first and falls back to initialize on "method not found".
    discover = rpc(client, "server/discover", {"protocolVersion": "2026-07-28"})
    assert discover.status_code == 200
    assert discover.json() == {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found: server/discover"}}

    initialize = rpc(client, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "2.1"}})
    assert initialize.status_code == 200 and initialize.headers["content-type"] == "application/json"
    result = initialize.json()["result"]
    assert result["protocolVersion"] == "2025-11-25"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "omnimaestro"
    # An unsupported version gets the server's latest.
    assert rpc(client, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == "2025-11-25"

    initialized = rpc(client, "notifications/initialized", id_=None)
    assert (initialized.status_code, initialized.content) == (202, b"")
    assert rpc(client, "ping").json()["result"] == {}

    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert [tool["name"] for tool in tools] == TOOL_NAMES
    assert {tool["name"]: tool["inputSchema"]["required"] for tool in tools} == {
        "spec_submit": ["content"],
        "plan_submit": ["content"],
        "card_check_task": ["card_id", "task_id"],
        "card_set_criterion": ["card_id", "criterion_id", "result", "evidence"],
        "card_submit": ["card_id", "summary"],
    }
    assert tools[3]["inputSchema"]["properties"]["result"]["enum"] == ["passed", "failed"]

    called = rpc(client, "tools/call", {"name": "card_check_task", "arguments": {"card_id": "CARD-01", "task_id": "T1"},
                                        "_meta": {"claudecode/toolUseId": "toolu_1"}}, **{SESSION_HEADER: "gen-1"})
    assert called.json()["result"] == {"content": [{"type": "text", "text": "CARD-01 T1 marked as done."}], "isError": False}
    assert rpc(client, "tools/call", {"name": "nope", "arguments": {}}).json()["error"]["code"] == -32602

    assert client.get(MCP_PATH).status_code == 405
    assert client.post(MCP_PATH, content=b"{not json").json()["error"]["code"] == -32700
    assert rpc(client, "ping", Origin="https://evil.example").status_code == 403
    assert rpc(client, "ping", Origin="http://localhost:6868").status_code == 200


def test_sdk_client_lists_the_five_tools(env):
    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env[0])) as http:
            async with Client(streamable_http_client(f"http://127.0.0.1{MCP_PATH}", http_client=http)) as client:
                return client.protocol_version, (await client.list_tools()).tools

    protocol, tools = asyncio.run(run())
    assert protocol == "2025-11-25"
    assert [tool.name for tool in tools] == TOOL_NAMES


def test_mcp_is_served_on_the_omnimaestro_port_next_to_the_ui(env):
    """Real HTTP on a real socket, as the agents reach it (`agents.mcp_url(port)`)."""
    app, root, events, vault = env
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        assert wait_for(lambda: server.started, timeout=10)

        async def run():
            async with httpx2.AsyncClient(headers={SESSION_HEADER: "spec-1"}) as http:
                async with Client(streamable_http_client(mcp_url(port), http_client=http)) as client:
                    return await client.call_tool("spec_submit", {"content": "# SPEC over HTTP\n"})

        result = asyncio.run(run())
        assert not result.is_error, text(result)
        assert vault("alpha", 1).read_spec().body == "# SPEC over HTTP\n"
        assert httpx2.get(f"http://127.0.0.1:{port}/").status_code == 200  # the UI, same port
    finally:
        server.should_exit = True
        thread.join(timeout=10)


# --- Effects --------------------------------------------------------------------


def test_spec_submit_stores_the_spec_under_review(env):
    app, root, events, vault = env
    result = call(app, "spec-1", "spec_submit", {"content": "# SPEC\n\nWhat to build.\n"})

    assert not result.is_error, text(result)
    spec = vault("alpha", 1).read_spec()
    assert (spec.status, spec.body, spec.session_id) == ("under_review", "# SPEC\n\nWhat to build.\n", "spec-1")
    row = index_plan(app, "alpha", 1)
    assert (row["spec_status"], row["spec_updated_at"]) == ("under_review", spec.updated_at)
    assert events == [Event("spec_submitted", "alpha", 1, None, "spec-1", {})]


def test_plan_submit_validates_and_stores_the_plan_under_review(env):
    app, root, events, vault = env
    result = call(app, "plan-2", "plan_submit", {"content": VALID_PLAN})

    assert not result.is_error, text(result)
    plan = vault("alpha", 2).read_plan()
    assert (plan.status, plan.body) == ("under_review", VALID_PLAN)
    row = index_plan(app, "alpha", 2)
    assert (row["plan_status"], row["plan_updated_at"], row["stage"]) == ("under_review", plan.updated_at, "planning")
    assert events == [Event("plan_submitted", "alpha", 2, None, "plan-2", {})]


def test_plan_submit_with_an_invalid_plan_returns_the_errors_and_keeps_under_development(env):
    app, root, events, vault = env
    invalid = VALID_PLAN.replace("## Patterns", "## Standards").replace("Depends on: CARD-01", "Depends on: CARD-09")
    with pytest.raises(PlanValidationError) as expected:
        parse_plan(invalid)
    before = snapshot(root)

    result = call(app, "plan-2", "plan_submit", {"content": invalid})

    assert result.is_error
    assert result.structured_content == {"errors": expected.value.errors} and len(expected.value.errors) >= 2
    assert all(error in text(result) for error in expected.value.errors)
    assert snapshot(root) == before
    assert vault("alpha", 2).read_plan().status == "under_development"
    assert index_plan(app, "alpha", 2)["plan_status"] == "under_development"
    assert events == []


def test_card_check_task_marks_the_task_of_the_callers_plan_only(env):
    app, root, events, vault = env
    beta_before = snapshot(root / "beta")

    result = call(app, "gen-1", "card_check_task", {"card_id": "CARD-01", "task_id": "T2"})

    assert not result.is_error, text(result)
    card = vault("alpha", 3).read_card("CARD-01")
    assert [task.done for task in card.tasks] == [False, True]
    assert "- [x] T2: Configurar os testes:" in vault("alpha", 3).card_path("CARD-01").read_text()
    assert index_card(app, "alpha", 3, "CARD-01")["updated_at"] == card.updated_at
    # Same card id in another Project's Plan: untouched.
    assert snapshot(root / "beta") == beta_before
    assert events == [Event("task_checked", "alpha", 3, "CARD-01", "gen-1", {"task_id": "T2"})]


def test_card_set_criterion_records_result_and_evidence(env):
    app, root, events, vault = env
    result = call(app, "eval-2", "card_set_criterion", {"card_id": "CARD-02", "criterion_id": "C2", "result": "failed", "evidence": "GET /api -> 404"})

    assert not result.is_error, text(result)
    card = vault("alpha", 3).read_card("CARD-02")
    assert [(c.id, c.result, c.evidence) for c in card.criteria] == [("C1", None, None), ("C2", "failed", "GET /api -> 404")]
    assert "  - **Result:** failed\n  - **Evidence:** GET /api -> 404" in vault("alpha", 3).card_path("CARD-02").read_text()
    assert index_card(app, "alpha", 3, "CARD-02")["updated_at"] == card.updated_at
    assert events == [Event("criterion_set", "alpha", 3, "CARD-02", "eval-2", {"criterion_id": "C2", "result": "failed"})]


def test_card_submit_records_the_generator_summary_without_moving_the_card(env):
    app, root, events, vault = env
    first = call(app, "gen-1", "card_submit", {"card_id": "CARD-01", "summary": "first try"})
    second = call(app, "gen-1", "card_submit", {"card_id": "CARD-01", "summary": "src/pkg created; uv run pytest: 3 passed"})

    assert not first.is_error and not second.is_error, text(second)
    card = vault("alpha", 3).read_card("CARD-01")
    assert card.column == "executing"  # the engine moves it, from the final JSON
    assert [(e.iteration, e.kind, e.text) for e in card.log] == [(0, "generator", "src/pkg created; uv run pytest: 3 passed")]
    row = index_card(app, "alpha", 3, "CARD-01")
    assert (row["column"], row["updated_at"]) == ("executing", card.updated_at)
    assert events[-1] == Event("card_submitted", "alpha", 3, "CARD-01", "gen-1", {"summary": "src/pkg created; uv run pytest: 3 passed", "iteration": 0})
    assert len(events) == 2


# --- Rejections -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("session", "tool", "arguments", "message"),
    [
        (None, "spec_submit", {"content": "# S"}, "Missing X-Omnimaestro-Session"),
        ("nobody", "spec_submit", {"content": "# S"}, "Unknown session nobody"),
        ("plan-2", "spec_submit", {"content": "# S"}, "has no specifier role"),
        ("spec-1", "plan_submit", {"content": VALID_PLAN}, "has no planner role"),
        ("spec-2", "spec_submit", {"content": "# S"}, "frozen"),
        ("plan-alpha-3", "plan_submit", {"content": VALID_PLAN}, "frozen"),
        ("gen-2", "card_check_task", {"card_id": "CARD-01", "task_id": "T1"}, "not of CARD-01"),
        ("gen-1", "card_check_task", {"card_id": "CARD-09", "task_id": "T1"}, "not of CARD-09"),
        ("gen-1", "card_check_task", {"card_id": "CARD-01", "task_id": "T9"}, "unknown task T9"),
        ("eval-2", "card_check_task", {"card_id": "CARD-02", "task_id": "T1"}, "has no generator role"),
        ("gen-2", "card_set_criterion", {"card_id": "CARD-02", "criterion_id": "C1", "result": "passed", "evidence": "ok"}, "has no evaluator role"),
        ("eval-old", "card_set_criterion", {"card_id": "CARD-02", "criterion_id": "C1", "result": "passed", "evidence": "ok"}, "Unknown session eval-old"),
        ("eval-2", "card_set_criterion", {"card_id": "CARD-02", "criterion_id": "C1", "result": "maybe", "evidence": "ok"}, "invalid result 'maybe'"),
        ("eval-2", "card_set_criterion", {"card_id": "CARD-02", "criterion_id": "C9", "result": "passed", "evidence": "ok"}, "unknown criterion C9"),
        ("eval-2", "card_set_criterion", {"card_id": "CARD-02", "criterion_id": "C1", "result": "passed", "evidence": " "}, "evidence is required"),
        ("gen-3", "card_submit", {"card_id": "CARD-03", "summary": "late"}, "CARD-03 is in done; the generator tools are accepted only while the card is in executing"),
        # Column-scoped tools: the generator only while executing, the evaluator only while reviewing.
        ("gen-2", "card_check_task", {"card_id": "CARD-02", "task_id": "T1"}, "CARD-02 is in reviewing; the generator tools are accepted only while the card is in executing"),
        ("gen-2", "card_submit", {"card_id": "CARD-02", "summary": "late"}, "CARD-02 is in reviewing; the generator tools are accepted only while the card is in executing"),
        ("eval-1", "card_set_criterion", {"card_id": "CARD-01", "criterion_id": "C1", "result": "passed", "evidence": "ok"},
         "CARD-01 is in executing; the evaluator tools are accepted only while the card is in reviewing"),
        ("gen-1", "card_submit", {"card_id": "CARD-01"}, "summary is required"),
        ("gen-1", "card_submit", {"card_id": "CARD-01", "summary": "s", "extra": "x"}, "Unexpected argument(s) extra"),
    ],
)
def test_invalid_calls_are_rejected_and_change_no_file(env, session, tool, arguments, message):
    app, root, events, vault = env
    before = snapshot(root)

    result = call(app, session, tool, arguments)

    assert result.is_error
    assert message in text(result)
    assert snapshot(root) == before
    assert events == []


def test_a_stale_index_never_authorizes_a_call(env):
    """The index only locates the target; ownership is checked again on the files."""
    app, root, events, vault = env
    plan = vault("alpha", 3)
    plan.index = None  # change the file behind the index's back
    plan.update_card("CARD-01", set_fields(generator_session_id="gen-new"))
    before = snapshot(root)

    result = call(app, "gen-1", "card_check_task", {"card_id": "CARD-01", "task_id": "T1"})

    assert result.is_error and "no longer the generator" in text(result)
    assert snapshot(root) == before


# --- Events -----------------------------------------------------------------------


def test_event_stream_receives_changes_published_from_other_threads(env):
    app = env[0]

    async def run():
        stream = app.state.events.stream()
        # Tool calls run in a worker thread, like the MCP endpoint's.
        await asyncio.to_thread(app.state.events.publish, Event("task_checked", "alpha", 3, "CARD-01", "gen-1", {"task_id": "T1"}))
        received = await asyncio.wait_for(anext(stream), timeout=5)
        await stream.aclose()
        return received

    assert asyncio.run(run()) == Event("task_checked", "alpha", 3, "CARD-01", "gen-1", {"task_id": "T1"})


def test_a_failing_subscriber_neither_fails_the_call_nor_starves_the_others(env):
    app, root, events, vault = env
    app.state.events.subscribe(lambda event: 1 / 0)
    later: list[Event] = []
    app.state.events.subscribe(later.append)

    result = call(app, "gen-1", "card_check_task", {"card_id": "CARD-01", "task_id": "T1"})

    assert not result.is_error
    assert events == later and len(later) == 1


def test_unsubscribe_stops_delivery(env):
    bus = env[0].state.events
    received: list[Event] = []
    unsubscribe = bus.subscribe(received.append)
    bus.publish(Event("a", "alpha", 1))
    unsubscribe()
    bus.publish(Event("b", "alpha", 1))
    assert [event.kind for event in received] == ["a"]
