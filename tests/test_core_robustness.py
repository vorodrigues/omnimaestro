"""Robustness of the reconciliation engine (PLAN-1-1 Phase 10): lost SSE events, sessions orphaned by a crash and a
persistently failing effect type, end to end against the fake Omnigent."""

import asyncio
import json

import pytest

from omnimaestro.agent_context import generator_message
from omnimaestro.agents import GENERATOR, SPECIFIER
from omnimaestro.omnigent_client import LABEL_KEY, OmnigentClient, session_key
from test_core import (  # noqa: F401 (fixtures)
    ANSWER, DESCRIPTION, PROJECT, QUESTION, SPEC_BODY, TITLE, briefed, fake, kinds, mcp, messages, out, project, running, smtp_args, tool, until,
)
from test_core_cards import DAG_PLAN, assigned, card_emails, commits, evaluate, finish, generate, ready, session_creations, to_backlog, unstamped


def labelled(fake, key: str) -> list[str]:
    return [sid for sid, s in fake.sessions.items() if (s.get("labels") or {}).get(LABEL_KEY) == key]


def without_hints(app) -> None:
    """No SSE at all: every observation must come from the tick's snapshot reads."""
    app.state.engine.hints.follow = lambda sessions: None


# --- Lost SSE events --------------------------------------------------------------


def test_a_lost_question_resolution_or_turn_end_event_is_recovered_by_the_tick_for_documents_and_cards(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            without_hints(app)
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")

            # Document: a question only the snapshot shows, then resolved in Omnigent without any event.
            fake.sessions[specifier]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_spec().attention == "question")
            fake.sessions[specifier]["pending_elicitations"].clear()
            await until(lambda: vault.read_spec().attention == "none" and "question_resolved" in kinds(app))

            # Document: a planner turn end nobody signalled is re-prompted.
            assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
            await engine.approve(PROJECT, vault.number, "SPEC")
            planner = await briefed(vault, "PLAN")
            fake.reply(planner, "Thinking about the cards.")
            await until(lambda: "planner_reprompted" in kinds(app))
            assert (await mcp(app, planner, "plan_submit", DAG_PLAN))["isError"] is False
            await engine.approve(PROJECT, vault.number, "PLAN")

            # Card: the same three events of its generator.
            generator = await assigned(app, vault, "CARD-01")
            fake.sessions[generator]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            fake.sessions[generator]["pending_elicitations"].clear()
            await until(lambda: vault.read_card("CARD-01").attention == "none")
            await until(lambda: ready(vault, "CARD-01", generator))
            fake.reply(generator, json.dumps({"status": "completed", "summary": "Built it."}))
            await until(lambda: vault.read_card("CARD-01").column == "reviewing")
            assert engine.hints.watching == set()

    asyncio.run(scenario())


# --- Sessions orphaned by a crash ---------------------------------------------------


def test_a_generator_session_created_right_before_a_crash_is_adopted_at_restart_without_a_second_session(project, fake):
    key = session_key(PROJECT, 1, "CARD-01")

    async def first_run():
        # One agent slot: only CARD-01 starts. Its create reaches Omnigent but the answer is lost, and Omnimaestro stops
        # before it tries again: the session exists, labelled, and no file records it.
        async with running(project.parent, fake, "--max-concurrent-agents", "1", session_start_base_delay=60.0, session_start_max_delay=60.0) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
            await engine.approve(PROJECT, 1, "SPEC")
            planner = await briefed(vault, "PLAN")
            assert (await mcp(app, planner, "plan_submit", DAG_PLAN))["isError"] is False
            fake.drop_response("POST", "/v1/sessions")  # the next session created is CARD-01's generator
            await engine.approve(PROJECT, 1, "PLAN")
            await until(lambda: "start:with-remote/1/CARD-01" in app.state.engine.backoff)
            assert vault.read_card("CARD-01").generator_session_id is None
            return vault, app

    vault, first = asyncio.run(first_run())
    [orphan] = labelled(fake, key)
    creations = len(session_creations(fake, first, GENERATOR))

    async def second_run():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            adopted = await assigned(app, vault, "CARD-01")
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            expected = generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree)
            await asyncio.sleep(0.3)
            assert adopted == orphan and vault.read_card("CARD-01").generator_session_id == orphan
            assert list(map(unstamped, messages(fake, orphan))) == [unstamped(expected)]  # briefed once
            assert len(session_creations(fake, app, GENERATOR)) == creations and labelled(fake, key) == [orphan]
            await finish(app, fake, vault, "CARD-01")

    asyncio.run(second_run())


@pytest.mark.edge
def test_two_specifier_sessions_orphaned_by_a_crash_the_newest_is_adopted_and_the_other_archived(project, fake):
    key = session_key(PROJECT, 1, "SPEC")

    async def first_run():
        async with running(project.parent, fake, session_start_base_delay=60.0, session_start_max_delay=60.0) as app:
            fake.drop_response("POST", "/v1/sessions")
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await until(lambda: "start:with-remote/1/SPEC" in app.state.engine.backoff)
            return vault, app.state.omnigent

    vault, setup = asyncio.run(first_run())

    async def orphan_more():
        async with OmnigentClient(fake.url) as client:  # a second create that was never recorded either
            await client.create_session(
                agent_id=setup.agent_ids[SPECIFIER], project_id=setup.project_ids[PROJECT], host_id=setup.host_id,
                workspace=project, title="orphan", key=key,
            )

    asyncio.run(orphan_more())
    older, newer = labelled(fake, key)

    async def second_run():
        async with running(project.parent, fake):
            assert await briefed(vault, "SPEC") == newer
            await until(lambda: fake.sessions[older]["archived"])
            assert len(messages(fake, newer)) == 1 and messages(fake, older) == []
            assert len(fake.calls("POST", "/v1/sessions")) == 2

    asyncio.run(second_run())


# --- A persistently failing effect type ----------------------------------------------


@pytest.mark.parametrize("failing", ["email", "commit", "interrupt"])
def test_a_persistently_failing_effect_type_never_holds_the_other_effects_of_the_card_nor_other_cards(project, fake, smtp_sink, failing):
    executor = {"email": "_SendEmail", "commit": "_Commit", "interrupt": "_Interrupt"}[failing]

    async def broken(effect):
        raise OSError(f"{failing} is down")

    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            setattr(app.state.engine.executors, executor, broken)
            vault = await to_backlog(app, fake, DAG_PLAN)
            a = await assigned(app, vault, "CARD-01")
            await assigned(app, vault, "CARD-03")
            for n in (1, 2, 3):  # no final JSON three times: CARD-01 blocked, owing an interrupt, a commit and an email
                await until(lambda: len(messages(fake, a)) == n and ready(vault, "CARD-01", a))  # the brief, then each re-prompt
                fake.reply(a, f"Not done yet ({n}).")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await finish(app, fake, vault, "CARD-03")

            await until(lambda: ("session_orphaned" if failing == "interrupt" else "session_interrupted") in kinds(app))
            if failing != "commit":
                await until(lambda: {"PLAN-001: CARD-01 blocked", "PLAN-001: CARD-03 done"} <= set(commits(project)))
            if failing != "email":
                await until(lambda: {f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A", f"[Omnimaestro] {PROJECT} PLAN-001 CARD-03 done: C"} <= set(card_emails(smtp_sink)))
            await until(lambda: kinds_of(vault) <= {failing})
            assert vault.read_card("CARD-03").column == "done" and vault.read_card("CARD-02").column == "backlog"
            assert kinds(app).count("card_blocked") == 1 and len([s for s in card_emails(smtp_sink) if "CARD-01 blocked" in s]) == (failing != "email")
            if failing == "interrupt":
                assert vault.read_card("CARD-01").alerts  # unconfirmed after its attempts: orphaned, the slot freed
            else:
                assert {e.type for e in vault.read_card("CARD-01").owed} == {failing}  # still owed, retried

    asyncio.run(scenario())


def kinds_of(vault) -> set[str]:
    """The owed effect types left on the cards."""
    return {effect.type for card in vault.list_cards() for effect in card.owed}


# --- Coverage of the invariants and the failure catalog (`edge`) -------------------------


def evaluator_reply(fake, session: str, verdict: str, criteria: list[str]) -> None:
    results = [{"id": cid, "result": "passed" if verdict == "approved" else "failed", "evidence": f"{cid}: {verdict}"} for cid in criteria]
    fake.reply(session, json.dumps({"verdict": verdict, "criteria": results, "summary": f"Verdict: {verdict}."}))


@pytest.mark.edge
def test_two_pending_questions_are_both_kept_and_answered_in_turn(project, fake):
    first, second = QUESTION, QUESTION | {"elicitation_id": "elicit_claude_second"}

    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            fake.sessions[specifier]["pending_elicitations"] += [first, second]
            await until(lambda: vault.read_spec().question is not None and len(vault.read_spec().queued_questions) == 1)
            assert (vault.read_spec().question["elicitation_id"], vault.read_spec().attention) == (first["elicitation_id"], "question")
            await engine.answer(PROJECT, 1, "SPEC", ANSWER)  # the current one
            spec = vault.read_spec()
            assert (spec.question["elicitation_id"], spec.queued_questions, spec.attention) == (second["elicitation_id"], [], "question")
            await engine.answer(PROJECT, 1, "SPEC", ANSWER, elicitation_id=second["elicitation_id"])
            await until(lambda: fake.sessions[specifier]["pending_elicitations"] == [] and not vault.read_spec().held_answers)
            assert vault.read_spec().attention == "none" and kinds(app).count("answer_delivered") == 2

    asyncio.run(scenario())


@pytest.mark.edge
def test_an_email_failing_for_its_whole_retry_window_is_dropped_with_an_event(project, fake, smtp_sink):
    async def broken(effect):
        raise OSError("SMTP down")

    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink), email_retry_window=0.3) as app:
            app.state.engine.executors._SendEmail = broken
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
            assert [e.type for e in vault.read_spec().owed] == ["email"]
            await until(lambda: "email_dropped" in kinds(app))
            assert vault.read_spec().owed == [] and vault.read_spec().status == "under_review"

    asyncio.run(scenario())


@pytest.mark.edge
def test_a_plan_approved_without_its_card_files_gets_them_at_restart(project, fake):
    from omnimaestro.vault import PlanVault

    def broken(self):
        raise OSError("disk full")

    async def first_run():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
            await engine.approve(PROJECT, 1, "SPEC")
            planner = await briefed(vault, "PLAN")
            assert (await mcp(app, planner, "plan_submit", DAG_PLAN))["isError"] is False
            with pytest.MonkeyPatch.context() as patch:  # not the `monkeypatch` fixture: its undo would drop the isolation fixtures
                patch.setattr(PlanVault, "create_cards", broken)
                await engine.approve(PROJECT, 1, "PLAN")
                await asyncio.sleep(0.3)
            assert vault.read_plan().status == "approved" and vault.list_cards() == []
            assert [e.data["transition"] for e in vault.read_plan().owed] == ["plan_approved"]  # the commit waits for the cards
            return vault

    vault = asyncio.run(first_run())

    async def second_run():
        async with running(project.parent, fake) as app:
            await until(lambda: [c.id for c in vault.list_cards()] == ["CARD-01", "CARD-02", "CARD-03"])
            await assigned(app, vault, "CARD-01")
            await until(lambda: vault.read_plan().owed == [])
            assert "PLAN-001: PLAN approved" in commits(project)

    asyncio.run(second_run())


@pytest.mark.edge
def test_a_superseded_evaluator_neither_asks_questions_nor_moves_the_card(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, vault, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            old = await assigned(app, vault, "CARD-01", "evaluator")
            await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: vault.read_card("CARD-01").column == "executing")
            fake.sessions[old]["pending_elicitations"].append(QUESTION)
            refused = await tool(app, old, "card_set_criterion", {"card_id": "CARD-01", "criterion_id": "C1", "result": "passed", "evidence": "late"})
            assert refused["isError"] is True
            await generate(app, fake, vault, "CARD-01", "Fixed.")
            await assigned(app, vault, "CARD-01", "evaluator", 2)
            evaluator_reply(fake, old, "approved", ["C1", "C2"])  # a late verdict of the first review
            await asyncio.sleep(0.4)
            card = vault.read_card("CARD-01")
            assert (card.column, card.attention, card.question, card.log[-1].kind) == ("reviewing", "none", None, "generator")
            assert "question_asked" not in kinds(app)

    asyncio.run(scenario())


@pytest.mark.edge
def test_a_rejection_that_cannot_be_delivered_stays_owed_the_stale_turn_end_is_ignored_and_it_is_sent_once(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, vault, "CARD-01", "evaluator")
            events = f"/v1/sessions/{generator}/events"
            fake.script("POST", events, 503, {"error": {"code": "unavailable", "message": "Omnigent is restarting"}})
            await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: vault.read_card("CARD-01").column == "executing" and len(fake.calls("POST", events)) >= 3)
            fake.reply(generator, json.dumps({"status": "completed", "summary": "Stale."}))  # an answer to the old message
            await asyncio.sleep(0.4)
            card = vault.read_card("CARD-01")
            assert card.column == "executing" and card.attention == "none" and [e.data["kind"] for e in card.owed] == ["instructions"]

            del fake.overrides[("POST", events)]
            await until(lambda: ready(vault, "CARD-01", generator))
            delivered = [i for i in fake.sessions[generator]["items"] if i["role"] == "user"]
            assert len(delivered) == 2  # the first message and the rejection, once
            await generate(app, fake, vault, "CARD-01", "Fixed.")
            await assigned(app, vault, "CARD-01", "evaluator", 2)

    asyncio.run(scenario())


@pytest.mark.edge
def test_an_offline_runner_is_relaunched_and_a_transient_relaunch_error_never_replaces_the_session(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            await assigned(app, vault, "CARD-03")
            creations = len(fake.calls("POST", "/v1/sessions"))
            fake.runners_come_online = False
            fake.runners[fake.sessions[generator]["runner_id"]]["online"] = False
            fake.sessions[generator]["runner_online"] = False
            retries = lambda: [r for r in fake.calls("POST", f"/v1/sessions/{generator}/events") if r.json.get("type") == "retry_session"]  # noqa: E731
            await until(lambda: len(retries()) >= 2)  # 503 runner_unavailable, tried again at the next reads
            assert vault.read_card("CARD-01").generator_session_id == generator
            fake.runners_come_online = True
            await until(lambda: fake.sessions[generator]["runner_online"])
            await asyncio.sleep(0.3)
            assert len(fake.calls("POST", "/v1/sessions")) == creations and vault.read_card("CARD-01").generator_session_id == generator
            assert "session_gone" not in kinds(app)
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, vault, "CARD-01", "evaluator")

    asyncio.run(scenario())


@pytest.mark.edge
def test_malformed_elicitations_and_stream_events_never_break_the_observation_and_an_unrenderable_question_is_recorded(project, fake, smtp_sink):
    bad = {"elicitation_id": "elicit_bad", "params": {"message": "Odd", "ask_user_question": {"questions": "not a list"}}}

    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            fake.streams[generator] = "event: session.status\ndata: {not json\n\ndata: [1, 2\n\n"
            fake.sessions[generator]["pending_elicitations"] += ["garbage", {"no_id": True}, bad]
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            card = vault.read_card("CARD-01")
            assert card.question["elicitation_id"] == "elicit_bad" and card.queued_questions == []
            await until(lambda: not vault.read_card("CARD-01").owed)  # its email cannot be rendered: dropped, logged
            assert [m for m in smtp_sink.messages if "question" in m["Subject"]] == []
            await assigned(app, vault, "CARD-03")
            await finish(app, fake, vault, "CARD-03")  # the other cards go on

    asyncio.run(scenario())


@pytest.mark.edge
def test_transient_read_errors_at_runtime_and_at_startup_never_lose_a_turn_end_nor_replace_the_session(project, fake):
    def broken(session):
        fake.script("GET", f"/v1/sessions/{session}", 500, {"error": {"code": "internal", "message": "boom"}})

    def fixed(session):
        del fake.overrides[("GET", f"/v1/sessions/{session}")]

    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            a, c = await assigned(app, vault, "CARD-01"), await assigned(app, vault, "CARD-03")
            await until(lambda: ready(vault, "CARD-01", a) and ready(vault, "CARD-03", c))
            broken(a)
            fake.reply(a, json.dumps({"status": "completed", "summary": "A built."}))
            await asyncio.sleep(0.4)
            assert vault.read_card("CARD-01").column == "executing"
            fixed(a)
            await until(lambda: vault.read_card("CARD-01").column == "reviewing")
            return vault, c, len(fake.calls("POST", "/v1/sessions"))

    vault, c, creations = asyncio.run(first_run())
    broken(c)
    fake.reply(c, json.dumps({"status": "completed", "summary": "C built."}))  # while Omnimaestro is down

    async def second_run():
        async with running(project.parent, fake) as app:
            await asyncio.sleep(0.5)
            assert vault.read_card("CARD-03").generator_session_id == c and vault.read_card("CARD-03").column == "executing"
            fixed(c)
            await until(lambda: vault.read_card("CARD-03").column == "reviewing")
            assert vault.read_card("CARD-03").log[-1].text == "C built."
            assert [r for r in fake.calls("POST", "/v1/sessions")][creations:] and "session_gone" not in kinds(app)

    asyncio.run(second_run())


@pytest.mark.edge
def test_the_effects_owed_by_a_block_written_right_before_a_crash_are_delivered_once_at_restart(project, fake, smtp_sink):
    async def hang(effect):
        await asyncio.Event().wait()

    async def first_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            engine.executors._SendEmail = engine.executors._Commit = hang
            a = await assigned(app, vault, "CARD-01")
            for n in (1, 2, 3):
                await until(lambda: len(messages(fake, a)) == n and ready(vault, "CARD-01", a))
                fake.reply(a, f"Not done yet ({n}).")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert {e.type for e in vault.read_card("CARD-01").owed} >= {"email", "commit"}
            return vault

    vault = asyncio.run(first_run())
    assert "PLAN-001: CARD-01 blocked" not in commits(project)

    async def second_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            await until(lambda: not vault.read_card("CARD-01").owed)
            await asyncio.sleep(0.3)
            assert commits(project).count("PLAN-001: CARD-01 blocked") == 1
            assert card_emails(smtp_sink).count(f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A") == 1
            assert vault.read_card("CARD-01").attention == "blocked" and "card_blocked" not in kinds(app)

    asyncio.run(second_run())


@pytest.mark.edge
def test_an_unexpected_error_reconciling_one_card_never_stops_the_other_cards(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            reconcile = engine._reconcile_card

            def failing(view, card, observed):
                if card.id == "CARD-01":
                    raise RuntimeError("unexpected")
                return reconcile(view, card, observed)

            engine._reconcile_card = failing
            vault = await to_backlog(app, fake)
            await assigned(app, vault, "CARD-03")
            assert vault.read_card("CARD-01").generator_session_id is None
            await finish(app, fake, vault, "CARD-03")
            engine._reconcile_card = reconcile
            await assigned(app, vault, "CARD-01")

    asyncio.run(scenario())
