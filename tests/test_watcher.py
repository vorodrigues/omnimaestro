"""Session watcher against the fake Omnigent: SSE events, snapshot reconciliation, de-duplication and turn ends."""

import asyncio

import pytest

from fake_omnigent import HOST_ID, FakeOmnigent, sse
from omnimaestro.omnigent_client import OmnigentClient
from omnimaestro.watcher import SessionWatcher

ELICITATION = {"elicitation_id": "elicit_1", "params": {"message": "Claude has a question", "ask_user_question": {"questions": []}}}


@pytest.fixture
def fake():
    fake = FakeOmnigent()
    fake.url = fake.start()
    yield fake
    fake.stop()


def watch(fake, tmp_path, scenario):
    """Run `scenario(watcher, session_id, calls)` with a watcher whose callbacks append to `calls`."""

    async def run():
        calls = []

        async def on_elicitation(session, elicitation):
            calls.append(("elicitation", session, elicitation))

        async def on_resolved(session, eid):
            calls.append(("resolved", session, eid))

        async def on_turn_end(session):
            calls.append(("turn_end", session))

        async with OmnigentClient(fake.url) as client:
            session = (await client.create_session(agent_id="a", project_id="p", host_id=HOST_ID, workspace=tmp_path, title="t"))["id"]
            watcher = SessionWatcher(client, on_elicitation=on_elicitation, on_resolved=on_resolved, on_turn_end=on_turn_end, reconnect_delay=0.02)
            try:
                await scenario(watcher, session, calls)
            finally:
                await watcher.close()
            return session, calls

    return asyncio.run(run())


def test_stream_events_are_reported_once_although_every_reconnection_replays_them(fake, tmp_path):
    async def scenario(watcher, session, calls):
        fake.sessions[session]["status"] = "running"  # turn ends come from the stream only
        fake.streams[session] = (
            sse("response.elicitation_request", {"type": "response.elicitation_request", "method": "elicitation/create", **ELICITATION})
            + sse("response.elicitation_resolved", {"type": "response.elicitation_resolved", "elicitation_id": "elicit_1", "action": "accept"})
            + sse("response.elicitation_resolved", {"type": "response.elicitation_resolved", "elicitation_id": "elicit_1"})
            + sse("session.status", {"status": "idle", "response_id": "resp_claude_1"})
        )
        watcher.watch(session)
        watcher.watch(session)  # idempotent
        await asyncio.sleep(0.3)
        assert len(fake.calls("GET", f"/v1/sessions/{session}/stream")) > 2

    session, calls = watch(fake, tmp_path, scenario)
    assert calls[:3] == [("elicitation", session, ELICITATION), ("resolved", session, "elicit_1"), ("turn_end", session)]
    assert set(calls[3:]) == {("turn_end", session)}  # a replayed stream repeats only the turn end


def test_snapshot_reconciliation_reports_pending_and_vanished_elicitations(fake, tmp_path):
    async def scenario(watcher, session, calls):
        fake.sessions[session]["status"] = "running"
        fake.sessions[session]["pending_elicitations"].append(ELICITATION)
        watcher.watch(session)
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        fake.sessions[session]["pending_elicitations"].clear()
        await asyncio.sleep(0.2)

    session, calls = watch(fake, tmp_path, scenario)
    assert calls == [("elicitation", session, ELICITATION), ("resolved", session, "elicit_1")]


def test_a_deleted_session_is_no_longer_watched(fake, tmp_path):
    async def scenario(watcher, session, calls):
        del fake.sessions[session]
        watcher.watch(session)
        await asyncio.sleep(0.2)
        assert watcher.watching == set()
        assert len(fake.calls("GET", f"/v1/sessions/{session}")) == 1

    watch(fake, tmp_path, scenario)


def test_unwatch_stops_the_requests(fake, tmp_path):
    async def scenario(watcher, session, calls):
        watcher.watch(session)
        await asyncio.sleep(0.1)
        watcher.unwatch(session)
        await asyncio.sleep(0.05)
        count = len(fake.requests)
        await asyncio.sleep(0.2)
        assert len(fake.requests) == count and watcher.watching == set()

    watch(fake, tmp_path, scenario)


def test_a_turn_end_missed_while_disconnected_is_reported_from_the_snapshot_once(fake, tmp_path):
    async def scenario(watcher, session, calls):
        fake.sessions[session]["status"] = "running"
        watcher.watch(session)
        await asyncio.sleep(0.1)
        assert calls == []
        fake.reply(session, "done")
        fake.once.clear()  # the turn ends while no stream reports it
        await asyncio.sleep(0.2)
        assert calls == [("turn_end", session)]  # once, although every reconnection sees it idle
        watcher.unwatch(session)
        watcher.watch(session)  # watching again (e.g. after a restart) reports it again: callbacks are idempotent
        await asyncio.sleep(0.1)

    session, calls = watch(fake, tmp_path, scenario)
    assert calls == [("turn_end", session), ("turn_end", session)]
