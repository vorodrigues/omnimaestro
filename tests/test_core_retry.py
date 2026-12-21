"""Retry by stage (SPEC-1-2 "Retry por estágio"): a card blocked in Reviewing without a verdict gets a new review, with
a new evaluator, without going back to its generator. The Executing destinations are covered in test_core_cards
(three rejections) and test_api_actions (blocked in Executing)."""

import asyncio

from omnimaestro.agent_context import evaluator_message
from omnimaestro.agents import EVALUATOR
from test_api_actions import api, item
from test_core import PROJECT, fake, messages, project, running, tool, until  # noqa: F401
from test_core_cards import assigned, generate, session_creations, started, to_backlog
from test_core_unrecorded import ONE_CARD


def test_retrying_a_card_blocked_by_the_reviewing_timeout_opens_a_new_review_with_a_new_evaluator(project, fake):
    async def scenario():
        async with running(project.parent, fake, session_start_attempts=1000) as app, api(app) as http:
            engine, now = app.state.engine, [0.0]
            engine.clock = lambda: now[0]  # reviewing_timeout: 1 h on the fake clock

            async def elapse(hours: float) -> None:
                now[0] += hours * 3600
                await asyncio.sleep(0.3)  # a few ticks

            vault = await to_backlog(app, fake, ONE_CARD)
            await assigned(app, vault, "CARD-01")
            generator = await generate(app, fake, vault, "CARD-01")
            old = await assigned(app, vault, "CARD-01", "evaluator")
            criterion = {"card_id": "CARD-01", "criterion_id": "C1", "result": "passed", "evidence": "Checked."}
            assert (await tool(app, old, "card_set_criterion", criterion))["isError"] is False
            fake.interrupt_settles = False  # acked; the old evaluator's turn stops only later
            await elapse(1)
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == "Reviewing exceeded its timeout of 3600 seconds."
            assert (await item(http, "CARD-01"))["retry_to"] == "reviewing"

            sent = len(messages(fake, generator))
            retried = await http.post(f"/api/projects/{PROJECT}/plans/1/cards/CARD-01/retry", json={"instructions": " Check C1 in the browser. "})
            assert retried.status_code == 200, retried.text
            card = vault.read_card("CARD-01")
            assert (card.column, card.iteration, card.attention) == ("reviewing", 0, "none")
            assert [(c.result, c.evidence) for c in card.criteria] == [(None, None)]
            assert [e.data["to"] for e in app.state.published if e.kind == "card_retried"] == ["reviewing"]
            await asyncio.sleep(0.5)
            assert len(session_creations(fake, app, EVALUATOR)) == 1  # the old evaluator's interrupt is not effective yet

            fake.finish_interrupt(old)
            new = await assigned(app, vault, "CARD-01", "evaluator", 2)
            kinds = [(e.kind, e.session) for e in app.state.published]
            assert new != old and kinds.index(("session_interrupted", old)) < kinds.index(("session_started", new))
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            expected = evaluator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree, "Check C1 in the browser.")
            assert messages(fake, new) == [expected] and "## Instructions from the user\n\nCheck C1 in the browser." in expected
            assert len(messages(fake, generator)) == sent and started(app, "CARD-01", "generator") == [generator]

            await elapse(0.99)  # the Reviewing clock starts again from zero
            assert vault.read_card("CARD-01").attention == "none"
            await elapse(0.01)
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")

    asyncio.run(scenario())
