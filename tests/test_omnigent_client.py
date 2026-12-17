"""Every client operation against the fake Omnigent: the request sent, the response interpreted, and the errors."""

import asyncio
import json

import pytest

from conftest import free_port
from fake_omnigent import HOST_ID, FakeOmnigent, sse
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import OmnigentAPIError, OmnigentClient, StreamEvent, last_assistant_text


@pytest.fixture
def fake():
    fake = FakeOmnigent()
    fake.url = fake.start()
    yield fake
    fake.stop()


def call(fake, operation):
    """Run `operation(client)` against the fake with a fresh client."""

    async def run():
        async with OmnigentClient(fake.url) as client:
            return await operation(client)

    return asyncio.run(run())


def new_session(fake, tmp_path) -> str:
    return call(fake, lambda c: c.create_session(agent_id="a", project_id="p", host_id=HOST_ID, workspace=tmp_path, title="t"))["id"]


# --- Server, hosts ----------------------------------------------------------


def test_health_info_and_hosts(fake):
    assert call(fake, lambda c: c.health()) is True
    assert call(fake, lambda c: c.info()) == {"status": "ok"}
    assert call(fake, lambda c: c.hosts()) == fake.hosts
    assert call(fake, lambda c: c.online_host_id()) == HOST_ID
    assert [(r.method, r.path) for r in fake.requests] == [("GET", "/health"), ("GET", "/v1/info"), ("GET", "/v1/hosts"), ("GET", "/v1/hosts")]


@pytest.mark.parametrize("host", [{"status": "offline", "configured_harnesses": {"native-claude": True}}, {"status": "online", "configured_harnesses": {"native-claude": "binary-missing"}}])
def test_no_usable_host_gives_none(fake, host):
    fake.hosts = [{"host_id": "h1", **host}]
    assert call(fake, lambda c: c.online_host_id()) is None


def test_unreachable_server_is_unhealthy_and_raises_a_clear_error():
    async def run(operation):
        async with OmnigentClient(f"http://127.0.0.1:{free_port()}") as client:
            return await operation(client)

    assert asyncio.run(run(lambda c: c.health())) is False
    with pytest.raises(OmnigentError, match="Omnigent GET /v1/hosts failed") as error:
        asyncio.run(run(lambda c: c.hosts()))
    assert not isinstance(error.value, OmnigentAPIError)


def test_web_url(fake):
    assert OmnigentClient("http://127.0.0.1:6767/").web_url("s1") == "http://127.0.0.1:6767/c/s1"


# --- Agents -----------------------------------------------------------------


def test_install_agent_posts_the_bundle_as_multipart(fake):
    from omnimaestro.agents import build_bundle

    bundle = build_bundle("omnimaestro-generator", 6868)
    agent = call(fake, lambda c: c.install_agent(bundle))
    assert agent["name"] == "omnimaestro-generator" and agent["version"] == 1
    request = fake.calls("POST", "/v1/agents")[0]
    assert request.headers["Content-Type"].startswith("multipart/form-data")
    assert b'name="bundle"' in request.body and bundle in request.body


@pytest.mark.parametrize(
    "status, body, code",
    [
        (400, {"error": {"code": "invalid_input", "message": "invalid agent bundle"}}, "invalid_input"),
        (409, {"error": {"code": "conflict", "message": "'x' is a server agent"}}, "conflict"),
        (413, {"detail": "bundle too large"}, None),
    ],
)
def test_install_agent_errors_carry_status_and_body(fake, status, body, code):
    fake.script("POST", "/v1/agents", status, body)
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.install_agent(b"not a bundle"))
    assert (error.value.status, error.value.body, error.value.code) == (status, body, code)
    assert f"POST /v1/agents failed with {status}" in str(error.value)


def test_list_and_get_agents(fake):
    fake.agents["a1"] = {"id": "a1", "name": "x"}
    assert call(fake, lambda c: c.list_agents()) == [{"id": "a1", "name": "x"}]
    assert fake.calls("GET", "/v1/agents")[0].query == {"scope": ["user"], "limit": ["50"]}
    assert call(fake, lambda c: c.get_agent("a1")) == {"id": "a1", "name": "x"}
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.get_agent("missing"))
    assert (error.value.status, error.value.code) == (404, "not_found")


# --- Projects ---------------------------------------------------------------


def test_ensure_project_creates_only_when_missing(fake):
    first = call(fake, lambda c: c.ensure_project("alpha"))
    again = call(fake, lambda c: c.ensure_project("alpha"))
    assert first == again
    assert [p["name"] for p in fake.projects] == ["alpha"]
    assert [r.json for r in fake.calls("POST", "/v1/projects")] == [{"name": "alpha"}]
    assert call(fake, lambda c: c.list_projects()) == fake.projects


def test_create_project_conflict_is_mapped(fake):
    fake.script("GET", "/v1/projects", 200, {"data": []})  # e.g. created concurrently after our GET
    fake.projects.append({"id": "p1", "name": "alpha"})
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.ensure_project("alpha"))
    assert (error.value.status, error.value.code) == (409, "already_exists")


# --- Sessions ---------------------------------------------------------------


def test_create_session_sends_an_absolute_realpath_workspace(fake, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    session = call(
        fake,
        lambda c: c.create_session(agent_id="a1", project_id="p1", host_id=HOST_ID, workspace=tmp_path / "link", title="PLAN-001 SPEC", labels={"k": "v"}),
    )
    body = fake.calls("POST", "/v1/sessions")[0].json
    assert body == {"agent_id": "a1", "project_id": "p1", "host_id": HOST_ID, "workspace": str(real.resolve()), "title": "PLAN-001 SPEC", "labels": {"k": "v"}}
    assert session["status"] == "idle" and session["id"]


def test_create_session_rejects_a_missing_workspace_before_calling_omnigent(fake, tmp_path):
    with pytest.raises(FileNotFoundError):
        call(fake, lambda c: c.create_session(agent_id="a", project_id="p", host_id="h", workspace=tmp_path / "missing", title="t"))
    assert fake.calls("POST", "/v1/sessions") == []


def test_create_session_error(fake, tmp_path):
    fake.script("POST", "/v1/sessions", 400, {"error": {"code": "invalid_input", "message": "workspace must be absolute"}})
    with pytest.raises(OmnigentAPIError) as error:
        new_session(fake, tmp_path)
    assert (error.value.status, error.value.code) == (400, "invalid_input")


def test_send_message(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    result = call(fake, lambda c: c.send_message(session_id, "hello"))
    assert result["queued"] is True and result["pending_id"]
    assert fake.calls("POST", f"/v1/sessions/{session_id}/events")[0].json == {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    }
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.send_message("missing", "hello"))
    assert error.value.status == 404


def test_snapshot_items_and_final_text(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    items = [
        {"id": "i1", "type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]},
        {"id": "i2", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "working"}]},
        {"id": "i3", "type": "function_call", "name": "mcp__plugin_omnimaestro-generator_omnimaestro__card_submit", "arguments": "{}", "call_id": "c1"},
        {"id": "i4", "type": "function_call_output", "call_id": "c1", "output": "ok"},
        {"id": "i5", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": '{"status": '}, {"type": "output_text", "text": '"completed"}'}]},
    ]
    fake.sessions[session_id]["items"] = items
    snapshot = call(fake, lambda c: c.get_session(session_id))
    assert snapshot["items"] == items
    assert fake.calls("GET", f"/v1/sessions/{session_id}")[0].query == {"include_items": ["true"]}
    page = call(fake, lambda c: c.list_items(session_id, limit=10, after="i1"))
    assert page["data"] == items[1:] and (page["first_id"], page["last_id"], page["has_more"]) == ("i2", "i5", False)
    assert fake.calls("GET", f"/v1/sessions/{session_id}/items")[0].query == {"limit": ["10"], "order": ["asc"], "after": ["i1"]}
    assert json.loads(last_assistant_text(page["data"])) == {"status": "completed"}
    assert last_assistant_text(items[:1]) is None


def test_stream_parses_sse_until_done(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.streams[session_id] = (
        ": comment\n\n"
        + sse("session.status", {"status": "running", "response_id": "resp_claude_1"})
        + sse("response.output_text.delta", {"delta": "hi", "message_id": "m1", "final": False})
        + 'event: response.output_item.done\ndata: {"item":\ndata:  {"type": "message"}}\n\n'
        + sse("session.status", {"status": "idle", "response_id": "resp_claude_1"})
        + "data: [DONE]\n\n"
        + sse("never.seen", {})
    )

    async def collect(client):
        return [event async for event in client.stream(session_id)]

    events = call(fake, collect)
    assert events == [
        StreamEvent("session.status", {"status": "running", "response_id": "resp_claude_1"}),
        StreamEvent("response.output_text.delta", {"delta": "hi", "message_id": "m1", "final": False}),
        StreamEvent("response.output_item.done", {"item": {"type": "message"}}),
        StreamEvent("session.status", {"status": "idle", "response_id": "resp_claude_1"}),
    ]
    assert [e.is_turn_end for e in events] == [False, False, False, True]
    assert not StreamEvent("session.status", {"status": "idle", "response_id": "resp_other"}).is_turn_end


def test_stream_error_is_mapped(fake):
    async def collect(client):
        return [event async for event in client.stream("missing")]

    with pytest.raises(OmnigentAPIError) as error:
        call(fake, collect)
    assert (error.value.status, error.value.code) == (404, "not_found")


def test_archive_session(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    assert call(fake, lambda c: c.archive_session(session_id))["archived"] is True
    assert fake.calls("PATCH", f"/v1/sessions/{session_id}")[0].json == {"archived": True}


# --- Elicitations -----------------------------------------------------------

ELICITATION = {
    "elicitation_id": "elicit_claude_1",
    "params": {
        "mode": "form",
        "message": "Claude asks",
        "tool_name": "AskUserQuestion",
        "ask_user_question": {"questions": [{"question": "Which color?", "header": "Color", "multiSelect": False, "options": [{"label": "Red", "description": "r"}]}]},
    },
}


def test_list_and_resolve_elicitations(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.sessions[session_id]["pending_elicitations"] = [ELICITATION]
    assert call(fake, lambda c: c.pending_elicitations(session_id)) == [ELICITATION]
    assert fake.calls("GET", f"/v1/sessions/{session_id}")[0].query == {"include_items": ["false"]}

    path = f"/v1/sessions/{session_id}/elicitations/elicit_claude_1/resolve"
    assert call(fake, lambda c: c.resolve_elicitation(session_id, "elicit_claude_1", {"Which color?": "Green (free text)"})) is True
    assert fake.calls("POST", path)[0].json == {"action": "accept", "content": {"Which color?": "Green (free text)"}}
    assert call(fake, lambda c: c.pending_elicitations(session_id)) == []
    # Like Omnigent, an already resolved (or unknown) id is accepted too: True never means it was pending.
    assert call(fake, lambda c: c.resolve_elicitation(session_id, "elicit_claude_1", {"Which color?": "Red"})) is True
    assert call(fake, lambda c: c.resolve_elicitation("missing", "elicit_claude_1", {"Which color?": "Red"})) is False  # session gone
    fake.script("POST", path, 409, {"error": {"code": "conflict", "message": "already resolved"}})
    assert call(fake, lambda c: c.resolve_elicitation(session_id, "elicit_claude_1", action="cancel")) is False
    assert fake.calls("POST", path)[-1].json == {"action": "cancel"}


def test_resolve_elicitation_server_error_raises(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.script("POST", f"/v1/sessions/{session_id}/elicitations/e1/resolve", 500, {"error": {"code": "internal_error", "message": "boom"}})
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.resolve_elicitation(session_id, "e1", {}))
    assert error.value.status == 500


# --- Terminal and runners ---------------------------------------------------


def test_terminals(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    assert [t["id"] for t in call(fake, lambda c: c.list_terminals(session_id))] == ["terminal_claude_main"]
    fake.script("GET", f"/v1/sessions/{session_id}/resources/terminals", 503, {"error": {"code": "runner_unavailable", "message": "runner offline"}})
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.list_terminals(session_id))
    assert (error.value.status, error.value.code) == (503, "runner_unavailable")
    client = OmnigentClient("http://127.0.0.1:6767")
    assert client.terminal_attach_url("s1", "terminal_claude_main") == "ws://127.0.0.1:6767/v1/sessions/s1/resources/terminals/terminal_claude_main/attach?read_only=true"
    assert OmnigentClient("https://h").terminal_attach_url("s1", "t", read_only=False) == "wss://h/v1/sessions/s1/resources/terminals/t/attach?read_only=false"


def test_relaunch_runner(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    call(fake, lambda c: c.clear_runner(session_id))  # Omnigent refuses a launch while a runner is bound
    launched = call(fake, lambda c: c.launch_runner(HOST_ID, session_id, tmp_path))
    assert launched["status"] == "launching"
    assert fake.calls("POST", f"/v1/hosts/{HOST_ID}/runners")[0].json == {"session_id": session_id, "workspace": str(tmp_path.resolve())}
    assert call(fake, lambda c: c.runner_status(launched["runner_id"]))["online"] is True
    fake.script("POST", f"/v1/hosts/{HOST_ID}/runners", 409, {"error": {"code": "conflict", "message": "host offline"}})
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.launch_runner(HOST_ID, session_id, tmp_path))
    assert error.value.status == 409
