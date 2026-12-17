"""Observing Omnigent from snapshots against the fake (aligned with Omnigent 0.20.0): paged items, sends checked before
a resend, labelled sessions, the turn-end predicate, interrupt confirmation and elicitation answers."""

import asyncio
import threading
import time

import pytest

from fake_omnigent import HOST_ID, FakeOmnigent
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import (
    LABEL_KEY, Delivery, OmnigentAPIError, OmnigentClient, Outgoing, StreamEvent, TurnEnd, new_stable_id, pending_id, session_key,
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


def busy(fake, tmp_path) -> str:
    """A session whose turn runs (its first message was taken) and whose TUI takes no further input yet."""
    session_id = new_session(fake, tmp_path)
    call(fake, lambda c: c.send_message(session_id, "Build CARD-01.", stable_id=new_stable_id()))
    fake.hold_inputs.add(session_id)
    return session_id


def test_after_an_ambiguous_failure_a_delivered_message_is_recognized_and_not_sent_again(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    fake.drop_response("POST", events_path(session_id))  # applied, never answered
    with pytest.raises(OmnigentError) as error:
        call(fake, lambda c: c.send_outgoing(out))
    assert not isinstance(error.value, OmnigentAPIError)

    assert call(fake, lambda c: c.delivery(out)) is Delivery.DELIVERED
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.DELIVERED
    posts = fake.calls("POST", events_path(session_id))
    assert len(posts) == 1 and posts[0].json["data"]["stable_id"] == out.stable_id
    assert user_texts(fake, session_id) == ["Build CARD-01."]


def test_a_message_still_queued_is_pending_and_never_sent_twice(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.hold_inputs.add(session_id)  # the TUI has not taken it yet
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    fake.drop_response("POST", events_path(session_id))
    with pytest.raises(OmnigentError):
        call(fake, lambda c: c.send_outgoing(out))
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert [e["pending_id"] for e in snapshot["pending_inputs"]] == [out.pending_id]
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.PENDING
    # Omnigent itself absorbs a resend while the first one is indexed.
    assert call(fake, lambda c: c.send_outgoing(out))["pending_id"] == out.pending_id
    fake.consume(session_id)
    assert user_texts(fake, session_id) == ["Build CARD-01."]
    assert call(fake, lambda c: c.delivery(out)) is Delivery.DELIVERED


def test_a_message_that_never_arrived_is_sent_again_with_the_same_stable_id(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    fake.script("POST", events_path(session_id), 502, {"error": {"code": "bad_gateway", "message": "upstream"}})
    with pytest.raises(OmnigentAPIError):
        call(fake, lambda c: c.send_outgoing(out))
    fake.overrides.clear()
    assert call(fake, lambda c: c.delivery(out)) is Delivery.MISSING
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.SENT
    assert [r.json["data"]["stable_id"] for r in fake.calls("POST", events_path(session_id))] == [out.stable_id, out.stable_id]
    assert user_texts(fake, session_id) == ["Build CARD-01."]


def test_a_missing_message_is_only_resent_once_the_session_is_quiescent(fake, tmp_path):
    session_id = busy(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Then CARD-02."))
    fake.script("POST", events_path(session_id), 502, {"error": {"code": "bad_gateway", "message": "upstream"}})
    with pytest.raises(OmnigentAPIError):
        call(fake, lambda c: c.send_outgoing(out))
    fake.overrides.clear()
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.PENDING  # busy: it could sit in the runner's buffer
    fake.reply(session_id, "CARD-01 done.")
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.SENT


def test_the_bound_tells_a_repeated_text_apart_and_is_required(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    first = call(fake, lambda c: c.prepare_message(session_id, "Please end with the final JSON."))
    call(fake, lambda c: c.send_outgoing(first))
    fake.reply(session_id, "Still working.")
    second = call(fake, lambda c: c.prepare_message(session_id, "Please end with the final JSON."))
    assert second.after == fake.sessions[session_id]["items"][-1]["id"]
    fake.script("POST", events_path(session_id), 502, {"error": {"code": "bad_gateway", "message": "upstream"}})
    with pytest.raises(OmnigentAPIError):
        call(fake, lambda c: c.send_outgoing(second))
    fake.overrides.clear()
    assert call(fake, lambda c: c.delivery(second)) is Delivery.MISSING  # the first one is before its bound
    assert call(fake, lambda c: c.ensure_message(second)) is Delivery.SENT
    assert user_texts(fake, session_id) == ["Please end with the final JSON."] * 2
    with pytest.raises(TypeError):
        Outgoing(session_id, "text", new_stable_id())  # no bound, no Outgoing


def test_a_message_the_tui_never_recorded_is_not_delivered_nor_ends_a_turn(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.hold_inputs.add(session_id)
    lost = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    call(fake, lambda c: c.send_outgoing(lost))
    later = call(fake, lambda c: c.prepare_message(session_id, "Also check the docs."))
    call(fake, lambda c: c.send_outgoing(later))
    fake.skip_native(session_id)  # the user message + `native_prompt_not_recorded` pair
    fake.consume(session_id)
    fake.reply(session_id, "Docs checked.")
    assert [i["type"] for i in fake.sessions[session_id]["items"]] == ["message", "error", "message", "message"]

    assert call(fake, lambda c: c.delivery(lost)) is Delivery.MISSING
    assert call(fake, lambda c: c.turn_end(lost)) is None  # the error item and the later turn are not its answer
    assert call(fake, lambda c: c.turn_end(later)) == TurnEnd()
    assert call(fake, lambda c: c.ensure_message(lost)) is Delivery.SENT  # same stable id: the skipped entry is gone
    fake.consume(session_id)
    assert call(fake, lambda c: c.delivery(lost)) is Delivery.DELIVERED
    assert call(fake, lambda c: c.turn_end(lost)) is None
    fake.reply(session_id, "CARD-01 built.")
    assert call(fake, lambda c: c.turn_end(lost)) == TurnEnd()


def test_a_message_cancelled_by_an_interrupt_is_renewed_under_a_fresh_stable_id(fake, tmp_path):
    session_id = busy(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Then CARD-02."))
    call(fake, lambda c: c.send_outgoing(out))
    call(fake, lambda c: c.interrupt(session_id))
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is True
    assert call(fake, lambda c: c.get_session(session_id))["pending_inputs"] == []  # flagged, hidden
    assert call(fake, lambda c: c.delivery(out)) is Delivery.MISSING
    # Resending under the old stable id is absorbed by the cancelled entry: it never arrives, and the client says so.
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.ABSORBED
    fake.consume(session_id)
    assert user_texts(fake, session_id) == ["Build CARD-01."]

    renewed = call(fake, lambda c: c.renew_message(out))
    assert (renewed.text, renewed.session_id) == (out.text, out.session_id) and renewed.stable_id != out.stable_id
    call(fake, lambda c: c.send_outgoing(renewed))
    fake.consume(session_id)
    assert user_texts(fake, session_id) == ["Build CARD-01.", "Then CARD-02."]
    assert call(fake, lambda c: c.delivery(renewed)) is Delivery.DELIVERED


def test_a_message_queued_past_the_pending_input_ttl_is_still_delivered_and_not_resent(fake, tmp_path):
    session_id = busy(fake, tmp_path)  # a long turn
    out = call(fake, lambda c: c.prepare_message(session_id, "Then CARD-02."))
    call(fake, lambda c: c.send_outgoing(out))
    assert call(fake, lambda c: c.delivery(out)) is Delivery.PENDING
    fake.advance(601)  # Omnigent forgets the queued input; the runner still holds it
    assert call(fake, lambda c: c.get_session(session_id))["pending_inputs"] == []
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.PENDING  # the turn still runs: no resend
    fake.reply(session_id, "CARD-01 done.")
    fake.consume(session_id)  # the runner pastes its buffer once the turn is over
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.DELIVERED
    assert user_texts(fake, session_id) == ["Build CARD-01.", "Then CARD-02."]
    assert len([r for r in fake.calls("POST", events_path(session_id)) if r.json.get("type") == "message"]) == 2


def test_accepted_limitation_a_message_past_the_ttl_seen_quiescent_before_the_runner_pastes_it_is_duplicated(fake, tmp_path):
    session_id = busy(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Then CARD-02."))
    call(fake, lambda c: c.send_outgoing(out))
    fake.advance(601)
    fake.reply(session_id, "CARD-01 done.")  # quiescent, and the runner has not pasted its buffer yet
    assert call(fake, lambda c: c.ensure_message(out)) is Delivery.SENT  # the index forgot it: forwarded again
    fake.consume(session_id)
    assert user_texts(fake, session_id) == ["Build CARD-01.", "Then CARD-02.", "Then CARD-02."]


def test_a_non_native_session_keeps_the_stable_id_as_the_item_id(fake, tmp_path):
    session_id = new_session(fake, tmp_path, harness="claude-sdk")
    out = call(fake, lambda c: c.prepare_message(session_id, "hello"))
    assert call(fake, lambda c: c.send_outgoing(out)) == {"queued": True, "item_id": out.stable_id}
    assert call(fake, lambda c: c.send_outgoing(out)) == {"queued": True, "item_id": out.stable_id}
    assert call(fake, lambda c: c.delivery(out)) is Delivery.DELIVERED
    assert user_texts(fake, session_id) == ["hello"]


# --- Labelled sessions -----------------------------------------------------------------------------


def test_a_session_created_with_its_key_is_found_by_listing(fake, tmp_path):
    key = session_key("alpha", 7, "CARD-02")
    assert key == "alpha/PLAN-007/CARD-02"
    for n in range(130):  # more than one page of sessions
        new_session(fake, tmp_path, agent_id=f"agent-{n % 2}", labels={LABEL_KEY: session_key("alpha", 7, f"CARD-{n + 10}")})
    started = time.time()  # the bound, taken right before the create
    wanted = new_session(fake, tmp_path, agent_id="agent-0", key=key, labels={"other": "kept"})
    for n in range(120):
        new_session(fake, tmp_path, agent_id="agent-1")
    assert fake.calls("POST", "/v1/sessions")[130].json["labels"] == {"other": "kept", LABEL_KEY: key}
    assert isinstance(fake.sessions[wanted]["created_at"], int)

    assert [s["id"] for s in call(fake, lambda c: c.find_sessions(key))] == [wanted]
    assert [s["id"] for s in call(fake, lambda c: c.find_sessions(key, agent_id="agent-0", created_after=started))] == [wanted]
    assert call(fake, lambda c: c.find_sessions(key, created_after=time.time() + 60)) == []
    assert len(fake.calls("GET", "/v1/sessions")) > 3  # paged
    call(fake, lambda c: c.archive_session(wanted))
    assert call(fake, lambda c: c.find_sessions(key)) == []
    assert [s["id"] for s in call(fake, lambda c: c.find_sessions(key, include_archived=True))] == [wanted]


def test_a_session_created_in_the_bound_s_own_second_is_never_cut_off(fake, tmp_path):
    older = new_session(fake, tmp_path, key="alpha/PLAN-001/SPEC")
    wanted = new_session(fake, tmp_path, key="alpha/PLAN-001/SPEC")
    fake.sessions[older]["created_at"] = 1_000_000_000 - 1
    fake.sessions[wanted]["created_at"] = 1_000_000_000
    found = call(fake, lambda c: c.find_sessions("alpha/PLAN-001/SPEC", created_after=1_000_000_000.97))
    assert [s["id"] for s in found] == [wanted]


def test_labels_patched_later_are_merged(fake, tmp_path):
    session_id = new_session(fake, tmp_path, key="alpha/PLAN-001/SPEC")
    call(fake, lambda c: c._request("PATCH", f"/v1/sessions/{session_id}", json={"labels": {"other": "x"}}))
    assert fake.sessions[session_id]["labels"] == {LABEL_KEY: "alpha/PLAN-001/SPEC", "other": "x"}


# --- Turn end, read from the snapshot ----------------------------------------------------------------


def test_the_turn_end_waits_for_the_queued_input_the_response_and_an_item_after_the_message(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.hold_inputs.add(session_id)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    ended = lambda: call(fake, lambda c: c.turn_end(out))  # noqa: E731
    call(fake, lambda c: c.send_outgoing(out))
    assert ended() is None  # still in pending_inputs (the session itself is idle)
    fake.consume(session_id)
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert snapshot["status"] == "running" and snapshot["active_response_id"].startswith("resp_claude_")
    assert ended() is None  # a response is active
    fake.sessions[session_id] |= {"status": "idle", "active_response_id": None}
    assert ended() is None  # idle, but no item after our message
    fake.reply(session_id, '{"status": "completed", "summary": "Done."}', response_id=None)
    assert ended() == TurnEnd()
    # The SSE turn end carried no response id: the stream hint would have missed it.
    [idle] = [e for e in stream(fake, session_id) if e.event == "session.status"]
    assert idle.data == {"status": "idle", "response_id": None} and not idle.is_turn_end


def test_only_a_pending_question_keeps_an_otherwise_ended_turn_open(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    call(fake, lambda c: c.send_outgoing(out))
    fake.reply(session_id, "Which catalog should I use?")
    assert call(fake, lambda c: c.turn_end(out)) == TurnEnd()
    fake.sessions[session_id]["pending_elicitations"] = [{"elicitation_id": "elicit_claude_1", "params": {}}]
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert (snapshot["status"], snapshot["active_response_id"], snapshot["pending_inputs"]) == ("idle", None, [])
    assert call(fake, lambda c: c.turn_end(out)) is None
    fake.sessions[session_id]["pending_elicitations"] = []
    assert call(fake, lambda c: c.turn_end(out)) == TurnEnd()


def test_a_failed_turn_is_a_turn_end_with_its_error(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    call(fake, lambda c: c.send_outgoing(out))
    fake.fail_turn(session_id)  # StopFailure, before any output: may be the previous turn's sticky status
    assert call(fake, lambda c: c.turn_end(out)) is None
    fake.sessions[session_id]["items"].append({"id": "item_err", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "API Error: 529"}]})
    failed = call(fake, lambda c: c.turn_end(out))
    assert failed == TurnEnd(True, {"code": "executor_error", "message": "API Error: 529 Overloaded"})

    retry = call(fake, lambda c: c.prepare_message(session_id, "Try again."))
    call(fake, lambda c: c.send_outgoing(retry))  # the next turn's busy edge clears the sticky failure
    assert call(fake, lambda c: c.get_session(session_id))["status"] == "running"
    assert call(fake, lambda c: c.turn_end(retry)) is None
    fake.disconnect_runner(session_id)  # no output after the message, but the runner is gone
    assert call(fake, lambda c: c.turn_end(retry)) == TurnEnd(True, {"code": "runner_disconnected", "message": "Runner disconnected unexpectedly."})


def test_the_turn_end_of_an_earlier_message_does_not_end_the_turn_of_a_later_one(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    first = call(fake, lambda c: c.prepare_message(session_id, "First."))
    call(fake, lambda c: c.send_outgoing(first))
    fake.reply(session_id, "Answer one.")
    second = call(fake, lambda c: c.prepare_message(session_id, "Second."))
    call(fake, lambda c: c.send_outgoing(second))
    fake.sessions[session_id] |= {"status": "idle", "active_response_id": None}  # e.g. between two edges
    assert call(fake, lambda c: c.turn_end(first)) == TurnEnd()
    assert call(fake, lambda c: c.turn_end(second)) is None
    fake.reply(session_id, "Answer two.")
    assert call(fake, lambda c: c.turn_end(second)) == TurnEnd()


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


def test_an_interrupt_flags_the_queued_inputs_which_absorb_resends_until_the_ttl(fake, tmp_path):
    session_id = busy(fake, tmp_path)
    stable_id = new_stable_id()
    call(fake, lambda c: c.send_message(session_id, "Two.", stable_id=stable_id))
    call(fake, lambda c: c.interrupt(session_id))
    assert call(fake, lambda c: c.get_session(session_id))["pending_inputs"] == []
    absorbed = call(fake, lambda c: c.send_message(session_id, "Two.", stable_id=stable_id))
    assert absorbed["pending_id"] == pending_id(session_id, stable_id)
    fake.consume(session_id)
    assert user_texts(fake, session_id) == ["Build CARD-01."]  # the runner dropped it, the resend never went out
    fake.advance(601)
    fake.hold_inputs.add(session_id)
    call(fake, lambda c: c.send_message(session_id, "Two.", stable_id=stable_id))  # evicted: forwarded again
    fake.consume(session_id)
    assert user_texts(fake, session_id) == ["Build CARD-01.", "Two."]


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


def test_a_bound_runner_must_be_cleared_before_a_launch_and_retry_session_relaunches(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    bound = fake.sessions[session_id]["runner_id"]
    assert call(fake, lambda c: c.runner_status(bound)) == {"runner_id": bound, "online": True}
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.launch_runner(HOST_ID, session_id, tmp_path))
    assert (error.value.status, error.value.body) == (400, {"detail": "session already has a runner bound"})

    launched = call(fake, lambda c: c.relaunch_runner(HOST_ID, session_id, tmp_path))  # clear, then launch
    assert fake.calls("PATCH", f"/v1/sessions/{session_id}")[-1].json == {"runner_id": ""}
    assert call(fake, lambda c: c.runner_status(launched["runner_id"]))["online"] is True
    assert call(fake, lambda c: c.runner_status(bound))["online"] is False
    assert call(fake, lambda c: c.get_session(session_id))["runner_id"] == launched["runner_id"]
    assert call(fake, lambda c: c.runner_status("runner_unknown"))["online"] is False

    assert call(fake, lambda c: c.retry_session(session_id)) == {"queued": False, "recovered": False, "recovery": "already_connected"}
    fake.disconnect_runner(session_id)
    assert call(fake, lambda c: c.retry_session(session_id)) == {"queued": False, "recovered": True, "recovery": "runner_relaunched"}
    assert call(fake, lambda c: c.get_session(session_id))["runner_online"] is True
    fake.disconnect_runner(session_id)
    fake.runners_come_online = False
    with pytest.raises(OmnigentAPIError) as error:
        call(fake, lambda c: c.retry_session(session_id))
    assert (error.value.status, error.value.code) == (503, "runner_unavailable")


# --- Each product condition on its own -----------------------------------------------------------------


def item(kind: str) -> dict:
    if kind == "assistant":
        return {"id": "item_" + new_stable_id(), "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Working."}]}
    return {"id": "item_" + new_stable_id(), "type": "function_call", "name": "Bash", "arguments": "{}", "call_id": "c1"}


@pytest.mark.parametrize("kind", ["assistant", "function_call"])
def test_a_running_turn_with_output_already_persisted_has_not_ended(fake, tmp_path, kind):
    session_id = new_session(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    call(fake, lambda c: c.send_outgoing(out))
    fake.sessions[session_id]["items"].append(item(kind))  # the forwarder persists items mid-turn
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert snapshot["status"] == "running" and snapshot["active_response_id"] and snapshot["pending_inputs"] == []
    assert call(fake, lambda c: c.turn_end(out)) is None
    fake.reply(session_id, "Done.")
    assert call(fake, lambda c: c.turn_end(out)) == TurnEnd()


def test_a_message_still_queued_has_not_ended_its_turn_even_after_a_same_text_item_and_output(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.hold_inputs.add(session_id)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    call(fake, lambda c: c.send_outgoing(out))
    # e.g. the same text typed in the terminal, and its answer: our own send is still queued.
    fake.sessions[session_id]["items"] += [
        {"id": "item_typed", "type": "message", "role": "user", "content": [{"type": "input_text", "text": "Build CARD-01."}]}, item("assistant"),
    ]
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert (snapshot["status"], snapshot["active_response_id"], [e["pending_id"] for e in snapshot["pending_inputs"]]) == ("idle", None, [out.pending_id])
    assert call(fake, lambda c: c.turn_end(out)) is None


def test_running_without_an_active_response_after_a_server_restart_is_neither_ended_nor_interrupted(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    call(fake, lambda c: c.send_outgoing(out))
    fake.sessions[session_id]["items"].append(item("assistant"))
    fake.restart_server()
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert (snapshot["status"], snapshot["active_response_id"]) == ("running", None)
    assert call(fake, lambda c: c.turn_end(out)) is None
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is False
    fake.reply(session_id, "Done.")
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is True
    assert call(fake, lambda c: c.turn_end(out)) == TurnEnd()


def test_a_non_native_running_turn_has_no_active_response_and_is_neither_ended_nor_interrupted(fake, tmp_path):
    session_id = new_session(fake, tmp_path, harness="claude-sdk")
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    call(fake, lambda c: c.send_outgoing(out))
    fake.sessions[session_id]["items"].append(item("function_call"))
    snapshot = call(fake, lambda c: c.get_session(session_id, include_items=False))
    assert (snapshot["status"], snapshot["active_response_id"]) == ("running", None)
    assert call(fake, lambda c: c.turn_end(out)) is None
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is False
    fake.reply(session_id, "Done.")
    assert call(fake, lambda c: c.interrupt_settled(session_id)) is True
    assert call(fake, lambda c: c.turn_end(out)) == TurnEnd()


def test_a_mirror_with_other_spacing_and_blocks_is_still_the_message(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    fake.reformat_mirrors = True
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01.\nUse the main catalog."))
    call(fake, lambda c: c.send_outgoing(out))
    assert [b["text"] for b in fake.sessions[session_id]["items"][-1]["content"]] == ["Build  CARD-01.", "Use  the  main  catalog."]
    assert call(fake, lambda c: c.delivery(out)) is Delivery.DELIVERED
    fake.reply(session_id, "Done.")
    assert call(fake, lambda c: c.turn_end(out)) == TurnEnd()


def test_a_vanished_page_cursor_restarts_the_search_for_the_message(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    filler = lambda k: {"id": f"item_{k:04d}", "type": "function_call", "name": "Bash", "arguments": "{}", "call_id": f"c{k}"}  # noqa: E731
    fake.sessions[session_id]["items"] = [filler(k) for k in range(10)]
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    call(fake, lambda c: c.send_outgoing(out))
    fake.sessions[session_id]["items"] += [filler(k) for k in range(10, 150)]
    fake.reply(session_id, "Done.")
    handle, pages = fake.handle, []

    def deleting_the_cursor_after_the_first_page(request):
        answer = handle(request)
        if request.path.endswith("/items") and request.query.get("order") == ["desc"]:
            pages.append(request.query.get("after"))
            if len(pages) == 1:
                fake.sessions[session_id]["items"] = [i for i in fake.sessions[session_id]["items"] if i["id"] != answer[1]["last_id"]]
        return answer

    fake.handle = deleting_the_cursor_after_the_first_page
    assert call(fake, lambda c: c.turn_end(out)) == TurnEnd()
    assert pages[0] is None and pages[1] is not None and pages[2] is None  # restarted from the newest item


def test_a_vanished_session_cursor_restarts_the_session_listing(fake, tmp_path):
    wanted = new_session(fake, tmp_path, key="alpha/PLAN-001/SPEC")
    for _ in range(130):
        new_session(fake, tmp_path)
    handle, pages = fake.handle, []

    def deleting_the_cursor_after_the_first_page(request):
        answer = handle(request)
        if request.method == "GET" and request.path == "/v1/sessions":
            pages.append(request.query.get("after"))
            if len(pages) == 1:
                del fake.sessions[answer[1]["last_id"]]
        return answer

    fake.handle = deleting_the_cursor_after_the_first_page
    assert [s["id"] for s in call(fake, lambda c: c.find_sessions("alpha/PLAN-001/SPEC"))] == [wanted]
    assert pages[0] is None and pages[1] is not None and pages[2] is None


def busy_edge_between_the_snapshot_and_the_items(fake, session_id):
    handle = fake.handle

    def starting_a_turn_when_the_items_are_read(request):
        if request.path.endswith("/items"):
            fake.sessions[session_id]["status"] = "running"  # the turn starts between the two reads
        return handle(request)

    fake.handle = starting_a_turn_when_the_items_are_read


def test_a_turn_starting_between_the_snapshot_and_the_items_is_not_taken_for_its_end(fake, tmp_path):
    session_id = new_session(fake, tmp_path, harness="claude-sdk")
    out = Outgoing(session_id, "Build CARD-01.", new_stable_id(), None)
    # A non-native send is persisted at once; the idle snapshot predates the turn's busy edge.
    fake.sessions[session_id]["items"] = [
        {"id": out.stable_id, "type": "message", "role": "user", "content": [{"type": "input_text", "text": out.text}]}, item("assistant"),
    ]
    busy_edge_between_the_snapshot_and_the_items(fake, session_id)
    assert call(fake, lambda c: c.turn_end(out)) is None


def test_a_turn_starting_between_the_snapshot_and_the_items_keeps_a_missing_message_pending(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    out = call(fake, lambda c: c.prepare_message(session_id, "Build CARD-01."))
    busy_edge_between_the_snapshot_and_the_items(fake, session_id)
    assert call(fake, lambda c: c.delivery(out)) is Delivery.PENDING


def test_no_request_sees_an_interrupt_acked_before_its_runner_edge(fake, tmp_path):
    session_id = new_session(fake, tmp_path)
    call(fake, lambda c: c.send_message(session_id, "Build CARD-01.", stable_id=new_stable_id()))
    fake.interrupt_edge_delay = 0.3
    seen = []

    def read_while_the_edge_runs():
        time.sleep(0.1)  # the ack is answered by now, the runner edge is still running
        seen.append(call(fake, lambda c: c.get_session(session_id, include_items=False))["status"])

    reader = threading.Thread(target=read_while_the_edge_runs)
    reader.start()
    assert call(fake, lambda c: c.interrupt(session_id)) == {"queued": False}
    reader.join()
    assert seen == ["idle"]  # served only once the edge was applied

    # Without the runner edge, a read after the ack always sees the turn still running.
    call(fake, lambda c: c.send_message(session_id, "Again.", stable_id=new_stable_id()))
    fake.interrupt_settles = False
    call(fake, lambda c: c.interrupt(session_id))
    assert call(fake, lambda c: c.get_session(session_id, include_items=False))["status"] == "running"
    fake.finish_interrupt(session_id)
    assert call(fake, lambda c: c.get_session(session_id, include_items=False))["status"] == "idle"
