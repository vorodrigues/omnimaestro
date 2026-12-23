"""Live parts of the UI API over a real server: the event stream, and each card's chat and terminal proxied from Omnigent."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx2
import pytest
import uvicorn
import websockets

from conftest import free_port
from fake_omnigent import sse
from omnimaestro.agents import MCP_PATH, SESSION_HEADER
from omnimaestro.omnigent_client import OmnigentClient
from test_core import (  # noqa: F401 (fixtures)
    ANSWER, DESCRIPTION, PROJECT, QUESTION, SPEC_BODY, TITLE, briefed, fake, mcp, messages, project, running, smtp_args, until,
)
from test_core_cards import DAG_PLAN, assigned, finish, ready


def card(name: str) -> str:
    return f"/api/projects/{PROJECT}/plans/1/cards/{name}"


@asynccontextmanager
async def serving(app):
    """The app (its lifespan already running) behind a real HTTP server on this loop: streams and WebSockets."""
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="warning", timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve())
    await until(lambda: server.started)
    try:
        yield f"127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def next_data(lines, timeout: float = 10.0) -> dict:
    """The next SSE `data:` payload (keep-alive comments skipped)."""
    async def read():
        async for line in lines:
            if line.startswith("data: "):
                return json.loads(line.removeprefix("data: "))
    return await asyncio.wait_for(read(), timeout)


def test_a_change_made_through_mcp_reaches_a_subscribed_client_without_a_new_query(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, serving(app) as host:
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            async with httpx2.AsyncClient(base_url=f"http://{host}", timeout=10) as http:
                async with http.stream("GET", "/api/events") as stream:
                    assert stream.headers["content-type"].startswith("text/event-stream")
                    lines = stream.aiter_lines()
                    assert await next_data(lines) == {"kind": "ready"}  # subscribed
                    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "spec_submit", "arguments": {"content": SPEC_BODY}}}
                    result = (await http.post(MCP_PATH, json=call, headers={SESSION_HEADER: specifier})).json()["result"]
                    assert result["isError"] is False
                    event = await next_data(lines)
                    while event["kind"] != "spec_submitted":
                        event = await next_data(lines)
                    assert (event["project"], event["plan"], event["card"], event["session"]) == (PROJECT, 1, "SPEC", specifier)
                    [spec] = event["snapshot"]["items"]
                    assert (spec["status"], spec["highlight"], spec["updated_at"]) == ("under_review", True, vault.read_spec().updated_at)

                    approved = await http.post(card("SPEC") + "/approve", json={"expected_updated_at": spec["updated_at"]})
                    assert approved.status_code == 200
                    event = await next_data(lines)
                    assert event["kind"] == "spec_approved" and event["snapshot"]["items"][0]["status"] == "approved"

    asyncio.run(scenario())


@pytest.mark.parametrize("email", [False, True], ids=["without-email", "with-email"])
def test_each_notifiable_event_reaches_the_event_stream_with_project_plan_item_and_type(project, fake, smtp_sink, email):
    async def scenario():
        async with running(project.parent, fake, *(smtp_args(smtp_sink) if email else [])) as app, serving(app) as host:
            engine, notified = app.state.engine, []
            async with httpx2.AsyncClient(base_url=f"http://{host}", timeout=10) as http, http.stream("GET", "/api/events") as stream:
                lines = stream.aiter_lines()
                assert await next_data(lines) == {"kind": "ready"}

                async def collect():
                    while True:
                        event = await next_data(lines, 120)
                        if event["notification"]:
                            notified.append(event["notification"])

                collector = asyncio.create_task(collect())
                vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
                specifier = await briefed(vault, "SPEC")
                fake.sessions[specifier]["pending_elicitations"].append(QUESTION)  # question
                await until(lambda: vault.read_spec().attention == "question")
                await engine.answer(PROJECT, 1, "SPEC", ANSWER)
                await until(lambda: not vault.read_spec().held_answers)
                await mcp(app, specifier, "spec_submit", SPEC_BODY)  # SPEC submitted
                fake.reply(specifier, "SPEC submitted.")
                await engine.approve(PROJECT, 1, "SPEC")
                planner = await briefed(vault, "PLAN")
                for turn in (1, 2, 3):  # PLAN blocked
                    await until(lambda: len(messages(fake, planner)) == turn and not vault.read_plan().owed)
                    fake.reply(planner, "No PLAN.")
                await until(lambda: vault.read_plan().attention == "blocked")
                await engine.regenerate(PROJECT, 1, "PLAN", "Use plan_submit.")
                await until(lambda: messages(fake, planner)[-1] == "Use plan_submit.")
                await mcp(app, planner, "plan_submit", DAG_PLAN)  # PLAN submitted
                fake.reply(planner, "PLAN submitted.")
                await engine.approve(PROJECT, 1, "PLAN")
                generator = await assigned(app, vault, "CARD-01")
                for turn in (1, 2, 3):  # card blocked
                    await until(lambda: len(messages(fake, generator)) == turn and ready(vault, "CARD-01", generator))
                    fake.reply(generator, "No final JSON.")
                await until(lambda: vault.read_card("CARD-01").attention == "blocked")
                await assigned(app, vault, "CARD-03")
                await finish(app, fake, vault, "CARD-03")  # card done
                await until(lambda: len(notified) == 6)
                collector.cancel()
            assert notified == [{"project": PROJECT, "plan": 1, "item": item, "type": kind} for item, kind in (
                ("SPEC", "question"), ("SPEC", "submitted"), ("PLAN", "plan_blocked"), ("PLAN", "submitted"), ("CARD-01", "blocked"), ("CARD-03", "done"),
            )]

    asyncio.run(scenario())


def test_the_chat_history_and_live_events_of_the_current_session_are_proxied(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, serving(app) as host:
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            fake.streams[specifier] = sse("response.output_text.delta", {"delta": "Olá"}) + sse("session.status", {"status": "idle"})
            async with httpx2.AsyncClient(base_url=f"http://{host}", timeout=10) as http:
                history = (await http.get(card("SPEC") + "/chat")).json()
                assert history["session_id"] == specifier
                assert [i["id"] for i in history["items"]] == [i["id"] for i in fake.sessions[specifier]["items"]] and history["items"]
                async with http.stream("GET", card("SPEC") + "/chat/stream") as stream:
                    events = [json.loads(line.removeprefix("data: ")) async for line in stream.aiter_lines() if line.startswith("data: ")]
                assert events == [
                    {"event": "omnimaestro.ready", "data": {"session_id": specifier}},
                    {"event": "response.output_text.delta", "data": {"delta": "Olá"}},
                    {"event": "session.status", "data": {"status": "idle"}},
                    {"event": "omnimaestro.end", "data": {"session_id": specifier}},
                ]
                assert (await http.get(card("PLAN") + "/chat")).status_code == 404  # no PLAN yet
                spec = (await http.get(card("SPEC"))).json()
                assert spec["omnigent_url"] == f"{fake.url}/c/{specifier}"

    asyncio.run(scenario())


def test_the_terminal_of_the_current_session_is_relayed_read_only(project, fake, monkeypatch):
    received, paths = [], []

    async def omnigent_terminal(ws):
        paths.append(ws.request.path)
        await ws.send(b"\x1b[2J\x1b[Hclaude> ready")
        async for message in ws:
            received.append(message)

    async def scenario():
        async with running(project.parent, fake) as app, serving(app) as host, websockets.serve(omnigent_terminal, "127.0.0.1", 0) as upstream:
            omnigent_ws = "ws" + fake.url.removeprefix("http")
            terminal_ws = f"ws://127.0.0.1:{upstream.sockets[0].getsockname()[1]}"
            attach = OmnigentClient.terminal_attach_url
            monkeypatch.setattr(OmnigentClient, "terminal_attach_url",
                                lambda self, *args, **kwargs: attach(self, *args, **kwargs).replace(omnigent_ws, terminal_ws))
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            resize = json.dumps({"type": "resize", "cols": 120, "rows": 40})
            async with websockets.connect(f"ws://{host}{card('SPEC')}/terminal") as ws:
                assert await asyncio.wait_for(ws.recv(), 10) == b"\x1b[2J\x1b[Hclaude> ready"
                await ws.send("ls\r")  # a keystroke: never forwarded to a read-only terminal
                await ws.send(resize)
                await until(lambda: received)
            await asyncio.sleep(0.2)
            assert received == [resize]
            assert paths == [f"/v1/sessions/{specifier}/resources/terminals/terminal_claude_main/attach?read_only=true"]

            async with websockets.connect(f"ws://{host}{card('PLAN')}/terminal") as ws:  # no PLAN yet
                try:
                    await asyncio.wait_for(ws.recv(), 10)
                except websockets.ConnectionClosed as closed:
                    assert closed.rcvd.code == 4404
                else:
                    raise AssertionError("the terminal of a card without a session must close")

    asyncio.run(scenario())
