"""Observing Omnigent from snapshots against the fake (aligned with Omnigent 0.20.0): paged items, sends checked before
a resend, labelled sessions, the turn-end predicate, interrupt confirmation and elicitation answers."""

import asyncio
import time

import pytest

from fake_omnigent import HOST_ID, FakeOmnigent
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import (
    LABEL_KEY, OmnigentAPIError, OmnigentClient, StreamEvent, new_stable_id, pending_id, session_key, turn_settled,
)


@pytest.fixture
def fake():
    fake = FakeOmnigent()
    fake.url = fake.start()
    yield fake
    fake.stop()


def call(fake, operation):
    async def run():
        async with OmnigentClient(fake.url) as client:
            return await operation(client)

    return asyncio.run(run())


def new_session(fake, tmp_path, **optional) -> str:
    body = {"agent_id": "a", "project_id": "p", "host_id": HOST_ID, "workspace": tmp_path, "title": "t"} | optional
    return call(fake, lambda c: c.create_session(**body))["id"]


def user_texts(fake, session_id) -> list[str]:
    return [item["content"][0]["text"] for item in fake.sessions[session_id]["items"] if item.get("role") == "user"]


def stream(fake, session_id) -> list[StreamEvent]:
    async def collect(client):
        return [event async for event in client.stream(session_id)]

    return call(fake, collect)


def events_path(session_id: str) -> str:
    return f"/v1/sessions/{session_id}/events"


# --- Paged items -------------------------------------------------------------------------------


def test_paged_read_returns_every_item_of_a_long_session_in_order(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    items = [{"id": f"item_{k:04d}", "type": "function_call" if k % 2 else "message", "role": "assistant", "content": []} for k in range(250)]
    fake.sessions[session_id]["items"] = list(items)

    assert call(fake, lambda c: c.list_all_items(session_id)) == items
    pages = fake.calls("GET", f"/v1/sessions/{session_id}/items")
    assert [r.query.get("after", [None])[0] for r in pages] == [None, "item_0099", "item_0199"]
    assert call(fake, lambda c: c.list_all_items(session_id, order="desc", page_size=60)) == items[::-1]
    assert call(fake, lambda c: c.list_all_items(session_id, after="item_0199")) == items[200:]
    # The snapshot alone holds only the latest 100.
    assert call(fake, lambda c: c.get_session(session_id))["items"] == items[-100:]


def test_an_unknown_cursor_is_a_stale_cursor_and_a_vanished_page_cursor_restarts_the_walk(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.sessions[session_id]["items"] = [{"id": f"item_{k:04d}", "type": "message", "role": "user", "content": []} for k in range(150)]
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.list_items(session_id, after="item_gone"))
    assert (error.value.status, error.value.code) == (400, "stale_cursor")
    with pytest.raises(OmnigentAPIError, match="stale_cursor"):
        call(fake, lambda c: c.list_all_items(session_id, after="item_gone"))  # the caller's own cursor is raised

    handle, pages = fake.handle, []

    def deleting_the_cursor_after_the_first_page(request):
        answer = handle(request)
        if request.path.endswith("/items"):
            pages.append(request.query.get("after"))
            if len(pages) == 1:
                fake.sessions[session_id]["items"].pop(99)  # page 1 ended on it
        return answer

    fake.handle = deleting_the_cursor_after_the_first_page
    walked = call(fake, lambda c: c.list_all_items(session_id))
    assert [i["id"] for i in walked] == [i["id"] for i in fake.sessions[session_id]["items"]] and len(walked) == 149
    assert pages == [None, ["item_0099"], None, ["item_0100"]]  # restarted from the first page


# --- Sends with a stable id, checked before any resend ---------------------------------------------


def test_after_an_ambiguous_failure_a_delivered_message_is_recognized_and_not_sent_again(fake, tmp_path):
    session_id, stable_id = new_session(fake, tmp_path), new_stable_id()
    fake.drop_response("POST", events_path(session_id))  # applied, never answered
    with pytest.raises(OmnigentError) as error:
        call(fake, lambda c: c.ensure_message(session_id, "Build CARD-01.", stable_id))
    assert not isinstance(error.value, OmnigentAPIError)

    assert call(fake, lambda c: c.message_delivered(session_id, stable_id, text="Build CARD-01.")) is True
    assert call(fake, lambda c: c.ensure_message(session_id, "Build CARD-01.", stable_id)) is False
    posts = fake.calls("POST", events_path(session_id))
    assert len(posts) == 1 and posts[0].json["data"]["stable_id"] == stable_id
    assert user_texts(fake, session_id) == ["Build CARD-01."]


def test_a_message_still_queued_counts_as_delivered(fake, tmp_path):
    session_id, stable_id = new_session(fake, tmp_path), new_stable_id()
    fake.hold_inputs.add(session_id)  # the TUI has not taken it yet
    fake.drop_response("POST", events_path(session_id))
    with pytest.raises(OmnigentError):
        call(fake, lambda c: c.send_message(session_id, "Build CARD-01.", stable_id=stable_id))
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert [e["pending_id"] for e in snapshot["pending_inputs"]] == [pending_id(session_id, stable_id)]
    assert call(fake, lambda c: c.ensure_message(session_id, "Build CARD-01.", stable_id)) is False
    # Omnigent itself absorbs a resend while the first one is queued.
    assert call(fake, lambda c: c.send_message(session_id, "Build CARD-01.", stable_id=stable_id))["pending_id"] == pending_id(session_id, stable_id)
    fake.consume(session_id)
    assert user_texts(fake, session_id) == ["Build CARD-01."]


def test_a_message_that_never_arrived_is_sent_again_with_the_same_stable_id(fake, tmp_path):
    session_id, stable_id = new_session(fake, tmp_path), new_stable_id()
    fake.script("POST", events_path(session_id), 502, {"error": {"code": "bad_gateway", "message": "upstream"}})
    with pytest.raises(OmnigentAPIError):
        call(fake, lambda c: c.ensure_message(session_id, "Build CARD-01.", stable_id))
    fake.overrides.clear()
    assert call(fake, lambda c: c.message_delivered(session_id, stable_id, text="Build CARD-01.")) is False
    assert call(fake, lambda c: c.ensure_message(session_id, "Build CARD-01.", stable_id)) is True
    assert [r.json["data"]["stable_id"] for r in fake.calls("POST", events_path(session_id))] == [stable_id, stable_id]
    assert user_texts(fake, session_id) == ["Build CARD-01."]


def test_a_repeated_text_is_told_apart_by_the_item_it_was_sent_after(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    call(fake, lambda c: c.ensure_message(session_id, "Please end with the final JSON.", new_stable_id()))
    fake.reply(session_id, "Still working.")
    after, second = call(fake, lambda c: c.last_item_id(session_id)), new_stable_id()
    fake.script("POST", events_path(session_id), 502, {"error": {"code": "bad_gateway", "message": "upstream"}})
    with pytest.raises(OmnigentAPIError):
        call(fake, lambda c: c.ensure_message(session_id, "Please end with the final JSON.", second, after=after))
    fake.overrides.clear()
    assert call(fake, lambda c: c.message_delivered(session_id, second, text="Please end with the final JSON.")) is True  # fooled
    assert call(fake, lambda c: c.message_delivered(session_id, second, text="Please end with the final JSON.", after=after)) is False
    assert call(fake, lambda c: c.ensure_message(session_id, "Please end with the final JSON.", second, after=after)) is True
    assert user_texts(fake, session_id) == ["Please end with the final JSON."] * 2


def test_a_non_native_session_keeps_the_stable_id_as_the_item_id(fake, tmp_path):
    session_id, stable_id = new_session(fake, tmp_path, harness="claude-sdk"), new_stable_id()
    assert call(fake, lambda c: c.send_message(session_id, "hello", stable_id=stable_id)) == {"queued": True, "item_id": stable_id}
    assert call(fake, lambda c: c.send_message(session_id, "hello", stable_id=stable_id)) == {"queued": True, "item_id": stable_id}
    assert call(fake, lambda c: c.message_delivered(session_id, stable_id)) is True  # by id, no text needed
    assert user_texts(fake, session_id) == ["hello"]


# --- Labelled sessions -----------------------------------------------------------------------------


def test_a_session_created_with_its_key_is_found_by_listing(fake, tmp_path):
    key = session_key("alpha", 7, "CARD-02")
    assert key == "alpha/PLAN-007/CARD-02"
    started = time.time()
    for n in range(130):  # more than one page of sessions
        new_session(fake, tmp_path, agent_id=f"agent-{n % 2}", labels={LABEL_KEY: session_key("alpha", 7, f"CARD-{n + 10}")})
    wanted = new_session(fake, tmp_path, agent_id="agent-0", key=key, labels={"other": "kept"})
    for n in range(120):
        new_session(fake, tmp_path, agent_id="agent-1")
    assert fake.calls("POST", "/v1/sessions")[130].json["labels"] == {"other": "kept", LABEL_KEY: key}

    assert [s["id"] for s in call(fake, lambda c: c.find_sessions(key))] == [wanted]
    assert [s["id"] for s in call(fake, lambda c: c.find_sessions(key, agent_id="agent-0", created_after=started))] == [wanted]
    assert call(fake, lambda c: c.find_sessions(key, created_after=time.time() + 60)) == []
    assert len(fake.calls("GET", "/v1/sessions")) > 3  # paged
    call(fake, lambda c: c.archive_session(wanted))
    assert call(fake, lambda c: c.find_sessions(key)) == []
    assert [s["id"] for s in call(fake, lambda c: c.find_sessions(key, include_archived=True))] == [wanted]


# --- Turn end, read from the snapshot ----------------------------------------------------------------


def test_the_turn_end_predicate_waits_for_the_queued_input_the_question_and_the_response(fake, tmp_path):
    session_id, stable_id, text = new_session(fake, tmp_path), new_stable_id(), "Build CARD-01."
    ended = lambda: call(fake, lambda c: c.turn_ended(session_id, stable_id, text=text))  # noqa: E731
    fake.hold_inputs.add(session_id)
    call(fake, lambda c: c.ensure_message(session_id, text, stable_id))
    assert ended() is False  # still in pending_inputs (the session itself is idle)
    fake.consume(session_id)
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert snapshot["status"] == "running" and snapshot["active_response_id"].startswith("resp_claude_")
    assert ended() is False  # a response is active
    fake.sessions[session_id]["pending_elicitations"] = [{"elicitation_id": "elicit_claude_1", "params": {}}]
    fake.sessions[session_id] |= {"status": "idle", "active_response_id": None}
    assert ended() is False  # a question is pending (and nothing came after the message yet)
    fake.sessions[session_id]["pending_elicitations"] = []
    assert ended() is False  # idle, but no item after our message
    fake.reply(session_id, '{"status": "completed", "summary": "Done."}', response_id=None)
    assert ended() is True
    # The SSE turn end carried no response id: the stream hint would have missed it.
    [idle] = [e for e in stream(fake, session_id) if e.event == "session.status"]
    assert idle.data == {"status": "idle", "response_id": None} and not idle.is_turn_end
    assert not turn_settled({"status": "idle", "pending_inputs": [{"pending_id": pending_id(session_id, stable_id)}]}, [pending_id(session_id, stable_id)])


def test_the_turn_end_of_an_earlier_message_does_not_end_the_turn_of_a_later_one(fake, tmp_path):
    session_id, first, second = new_session(fake, tmp_path), new_stable_id(), new_stable_id()
    call(fake, lambda c: c.ensure_message(session_id, "First.", first))
    fake.reply(session_id, "Answer one.")
    call(fake, lambda c: c.ensure_message(session_id, "Second.", second))
    fake.sessions[session_id] |= {"status": "idle", "active_response_id": None}  # e.g. between two edges
    assert call(fake, lambda c: c.turn_ended(session_id, first, text="First.")) is True
    assert call(fake, lambda c: c.turn_ended(session_id, second, text="Second.")) is False
    fake.reply(session_id, "Answer two.")
    assert call(fake, lambda c: c.turn_ended(session_id, second, text="Second.")) is True


# --- Interrupt confirmation ---------------------------------------------------------------------------


def test_an_interrupt_is_confirmed_only_once_the_snapshot_is_idle(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    call(fake, lambda c: c.send_message(session_id, "Build CARD-01.", stable_id=new_stable_id()))
    fake.interrupt_settles = False
    assert call(fake, lambda c: c.interrupt(session_id)) == {"queued": False}
    assert fake.sessions[session_id]["status"] == "running"  # the ack is no confirmation
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is False
    assert [e.event for e in stream(fake, session_id)] == ["session.interrupted"]  # published before any effect
    fake.finish_interrupt(session_id)
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is True

    # By default the runner edge follows right after the ack; with the runner offline it never comes.
    call(fake, lambda c: c.send_message(session_id, "Again.", stable_id=new_stable_id()))
    fake.interrupt_settles = True
    fake.sessions[session_id]["runner_online"] = False
    assert call(fake, lambda c: c.interrupt(session_id)) == {"queued": False}
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is False
    fake.sessions[session_id]["runner_online"] = True
    call(fake, lambda c: c.interrupt(session_id))
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is True
    assert call(fake, lambda c: c.interrupt_settled("missing")) is True  # a deleted session runs nothing


def test_a_delivered_interrupt_drops_the_queued_inputs(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    call(fake, lambda c: c.send_message(session_id, "One.", stable_id=new_stable_id()))
    fake.hold_inputs.add(session_id)
    queued = new_stable_id()
    call(fake, lambda c: c.send_message(session_id, "Two.", stable_id=queued))
    call(fake, lambda c: c.interrupt(session_id))
    assert call(fake, lambda c: c.get_session(session_id))["pending_inputs"] == []
    assert call(fake, lambda c: c.message_delivered(session_id, queued, text="Two.")) is False


# --- Elicitations: unknown ids are accepted, expiry, answers only to pending ids -------------------------


def test_answers_go_only_to_pending_elicitations_and_unknown_ids_are_accepted(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    resolve = f"/v1/sessions/{session_id}/elicitations/elicit_claude_1/resolve"
    assert call(fake, lambda c: c.answer_elicitation(session_id, "elicit_claude_1", {"Which?": "A"})) is False
    assert fake.calls("POST", resolve) == []
    assert call(fake, lambda c: c.resolve_elicitation(session_id, "elicit_claude_1", {"Which?": "A"})) is True  # 202 anyway
    fake.sessions[session_id]["pending_elicitations"] = [{"elicitation_id": "elicit_claude_1", "params": {}}]
    assert call(fake, lambda c: c.elicitation_pending(session_id, "elicit_claude_1")) is True
    assert call(fake, lambda c: c.answer_elicitation(session_id, "elicit_claude_1", {"Which?": "A"})) is True
    assert fake.calls("POST", resolve)[-1].json == {"action": "accept", "content": {"Which?": "A"}}
    assert call(fake, lambda c: c.elicitation_pending(session_id, "elicit_claude_1")) is False  # delivered


def test_an_expired_elicitation_leaves_the_snapshot_as_unanswered(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.sessions[session_id]["pending_elicitations"] = [{"elicitation_id": "elicit_claude_9", "params": {}}]
    fake.expire_elicitation(session_id, "elicit_claude_9")
    assert call(fake, lambda c: c.elicitation_pending(session_id, "elicit_claude_9")) is False
    assert call(fake, lambda c: c.answer_elicitation(session_id, "elicit_claude_9", {"Which?": "A"})) is False  # deliver as a message
    [resolved] = stream(fake, session_id)
    assert (resolved.event, resolved.data["elicitation_id"], resolved.data["reason"]) == ("response.elicitation_resolved", "elicit_claude_9", "unanswered")


# --- Runners ---------------------------------------------------------------------------------------------


def test_runner_status_tells_whether_a_launched_runner_is_online(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    launched = call(fake, lambda c: c.launch_runner(HOST_ID, session_id, tmp_path))
    assert call(fake, lambda c: c.runner_status(launched["runner_id"])) == {"runner_id": launched["runner_id"], "online": True}
    assert call(fake, lambda c: c.get_session(session_id))["runner_id"] == launched["runner_id"]
    fake.runners_come_online = False
    stuck = call(fake, lambda c: c.launch_runner(HOST_ID, session_id, tmp_path))
    assert call(fake, lambda c: c.runner_status(stuck["runner_id"]))["online"] is False
    assert call(fake, lambda c: c.runner_status("runner_unknown"))["online"] is False
