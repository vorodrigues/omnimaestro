"""A message Omnigent never recorded (SPEC-1-2 "Mensagem não gravada"): resent after `message_grace` with a fresh
stable id, up to 2 times; then the card or PLAN is blocked, or the SPEC gets an alert its next chat clears."""

import asyncio

from omnimaestro.agents import EVALUATOR, GENERATOR, PLANNER, SPECIFIER
from test_core import DESCRIPTION, PROJECT, SPEC_BODY, TITLE, briefed, document, fake, kinds, mcp, messages, project, running, smtp_args, until  # noqa: F401
from test_core_cards import assigned, evaluate, generate, ready, to_backlog

ONE_CARD = """# PLAN — One card

## Patterns

- Code in EN-US.

## Card DAG

CARD-01 only.

### CARD-01: A

Depends on:

#### Tasks
- [ ] Build A

#### Success Criteria
- [ ] A works

#### References
"""
REASON = "Omnigent did not record the engine's message after 3 sends (last error: RuntimeError)."


def lose(app, fake, agent: str, times: int | None = None) -> None:
    """The harness fails on the messages to sessions of `agent` (the first `times` ones, or all): an `error` item instead."""
    agent_id, lost = app.state.omnigent.agent_ids[agent], []

    def lost_input(session_id: str, content: list) -> bool:
        if fake.sessions[session_id]["agent_id"] != agent_id or (times is not None and len(lost) >= times):
            return False
        lost.append(session_id)
        return True

    fake.lose = lost_input


def fake_clock(engine) -> list[float]:
    now = [0.0]
    engine.clock = lambda: now[0]
    return now


def resent(app) -> list[int]:
    return [e.data["attempt"] for e in app.state.published if e.kind == "message_resent"]


def sent(last: dict | None, attempt: int) -> bool:
    return bool(last) and last.get("attempt", 0) == attempt


def test_the_card10_incident_an_evaluator_assignment_replaced_by_an_error_item_is_resent_and_its_approval_reaches_done(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            now = fake_clock(app.state.engine)
            lose(app, fake, EVALUATOR, times=1)
            vault = await to_backlog(app, fake, ONE_CARD)
            await assigned(app, vault, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            evaluator = await assigned(app, vault, "CARD-01", "evaluator")
            await until(lambda: ready(vault, "CARD-01", evaluator))
            [error] = fake.sessions[evaluator]["items"]  # the harness error took the assignment's place
            assert error["type"] == "error" and error["code"] == "RuntimeError"
            first = vault.read_card("CARD-01").last_message["stable_id"]
            await asyncio.sleep(0.3)
            assert resent(app) == []  # within message_grace
            now[0] += app.state.config.message_grace
            await until(lambda: sent(vault.read_card("CARD-01").last_message, 1) and ready(vault, "CARD-01", evaluator))
            last = vault.read_card("CARD-01").last_message
            sends = [r.json["data"] for r in fake.calls("POST", f"/v1/sessions/{evaluator}/events") if r.json.get("type") == "message"]
            assert [s["stable_id"] for s in sends] == [first, last["stable_id"]] and first != last["stable_id"]
            assert sends[0]["content"] == sends[1]["content"] and last["after"] == error["id"] and resent(app) == [1]

            await evaluate(app, fake, vault, "CARD-01", "approved")
            await until(lambda: vault.read_card("CARD-01").column == "done")

    asyncio.run(scenario())


def test_a_message_never_recorded_is_resent_twice_then_the_card_is_blocked_with_the_reason(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            now = fake_clock(app.state.engine)
            lose(app, fake, GENERATOR)
            vault = await to_backlog(app, fake, ONE_CARD)
            generator = await assigned(app, vault, "CARD-01")
            for attempt in (0, 1, 2):
                await until(lambda: sent(vault.read_card("CARD-01").last_message, attempt) and ready(vault, "CARD-01", generator))
                now[0] += app.state.config.message_grace
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == REASON and "card_blocked" in kinds(app)
            assert resent(app) == [1, 2] and len(messages(fake, generator)) == 3

    asyncio.run(scenario())


def test_a_message_that_shows_up_among_the_items_before_message_grace_is_not_resent(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            now = fake_clock(app.state.engine)
            vault = await to_backlog(app, fake, ONE_CARD)
            generator = await assigned(app, vault, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, vault, "CARD-01", "evaluator")
            fake.hold_inputs.add(generator)  # the generator's TUI does not take the rejection yet
            await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: ready(vault, "CARD-01", generator))
            fake.advance(fake.pending_ttl + 1)  # Omnigent forgets the queued input: no trace of it, the session idle
            now[0] += app.state.config.message_grace / 2
            await asyncio.sleep(0.3)
            fake.consume(generator)  # it shows up among the items
            now[0] += app.state.config.message_grace
            await asyncio.sleep(0.3)
            assert resent(app) == [] and len(messages(fake, generator)) == 2

    asyncio.run(scenario())


def test_a_planner_message_never_recorded_blocks_the_plan_with_the_reason_and_an_email(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            now = fake_clock(engine)
            lose(app, fake, PLANNER)
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            await briefed(vault, "PLAN")
            for attempt in (0, 1, 2):
                await until(lambda: sent(vault.read_plan().last_message, attempt) and not vault.read_plan().owed)
                now[0] += app.state.config.message_grace
            await until(lambda: vault.read_plan().attention == "blocked")
            assert vault.read_plan().blocked_reason == REASON + " Regenerate with instructions to resume it."
            await until(lambda: len(smtp_sink.messages) == 2)
            assert smtp_sink.messages[-1]["Subject"] == f"[Omnimaestro] {PROJECT} PLAN-001 PLAN blocked"
            assert resent(app) == [1, 2] and "plan_blocked" in kinds(app)

    asyncio.run(scenario())


def test_a_specifier_message_never_recorded_leaves_an_alert_on_the_spec_that_the_next_chat_clears(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            now = fake_clock(engine)
            lose(app, fake, SPECIFIER)
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            for attempt in (0, 1, 2):
                await until(lambda: sent(document(vault, "SPEC").last_message, attempt) and not document(vault, "SPEC").owed)
                now[0] += app.state.config.message_grace
            await until(lambda: document(vault, "SPEC").alerts)
            assert document(vault, "SPEC").alerts == [REASON + " Send a chat message to resume the specifier."] and resent(app) == [1, 2]

            fake.lose = None
            await engine.chat(PROJECT, 1, "SPEC", "Are you there?")
            await until(lambda: not document(vault, "SPEC").alerts)
            assert messages(fake, specifier)[-1] == "Are you there?"

    asyncio.run(scenario())
