"""The reconciliation engine (omnimaestro.core), Backlog to Done: dispatch, the agent-slot limit, iterations, merge,
blocking, Retry, publish and restart, against the fake Omnigent."""

import asyncio
import json
import logging
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from omnimaestro.agent_context import evaluator_message, generator_message, rebase_message, rejection_message, retry_message
from omnimaestro.agents import EVALUATOR, GENERATOR
from omnimaestro.api import detail as api_detail
from omnimaestro.core import EngineError
from omnimaestro.core.cards import parse_final_json
from omnimaestro.gitops import GitError
from omnimaestro.omnigent_client import LABEL_KEY
from test_core import (  # noqa: F401 (fixtures)
    DESCRIPTION, PROJECT, SPEC_BODY, TITLE, briefed, fake, kinds, mcp, messages, out, project, running, smtp_args, tool, until,
)

LOGGER = "omnimaestro.core.authority"
DAG_PLAN = """# PLAN — DAG

## Patterns

- Code in EN-US.

## Card DAG

CARD-01 → CARD-02; CARD-03 is independent.

### CARD-01: A

Depends on:

#### Tasks
- [ ] Build A

#### Success Criteria
- [ ] A works
- [ ] A is tested

#### References

### CARD-02: B

Depends on: CARD-01

#### Tasks
- [ ] Build B

#### Success Criteria
- [ ] B works

#### References

### CARD-03: C

Depends on:

#### Tasks
- [ ] Build C

#### Success Criteria
- [ ] C works

#### References
"""
QUESTION = {"elicitation_id": "elicit_claude_card", "params": {"mode": "form", "message": "Allow Bash?", "tool_name": "Bash"}}


# --- Helpers --------------------------------------------------------------------


async def to_backlog(app, fake, plan: str = DAG_PLAN, *, title: str = TITLE):
    """Create a Plan and approve its SPEC and PLAN (each agent ends its turn); the Backlog gets dispatched."""
    engine = app.state.engine
    vault = await engine.create_plan(PROJECT, title, DESCRIPTION)
    specifier = await briefed(vault, "SPEC")
    assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
    fake.reply(specifier, "SPEC submitted.")
    await engine.approve(PROJECT, vault.number, "SPEC")
    planner = await briefed(vault, "PLAN")
    assert (await mcp(app, planner, "plan_submit", plan))["isError"] is False
    fake.reply(planner, "PLAN submitted.")
    await engine.approve(PROJECT, vault.number, "PLAN")
    return vault


def started(app, card: str, role: str, plan: int = 1) -> list[str]:
    return [e.session for e in app.state.published if e.kind == "session_started" and (e.plan, e.card) == (plan, card) and e.data["role"] == role]


def ready(vault, card: str, session: str) -> bool:
    """The engine's latest message to `session` is delivered and nothing else is owed to it: its turn end is watched."""
    c = vault.read_card(card)
    return bool(c.last_message) and c.last_message["session_id"] == session and not [e for e in c.owed if e.type == "message"]


async def assigned(app, vault, card: str, role: str = "generator", n: int = 1) -> str:
    """The n-th session started for `card` in `role`, once its first message was delivered."""
    await until(lambda: len(started(app, card, role, vault.number)) >= n and started(app, card, role, vault.number)[n - 1] in vault.read_card(card).briefed_sessions)
    return started(app, card, role, vault.number)[n - 1]


async def generate(app, fake, vault, card: str, summary: str = "Built it.", *, submit: bool = True, final: str | None = None) -> str:
    """Play the generator once its latest message arrived: card_submit, then the final JSON. Returns its session."""
    session = vault.read_card(card).generator_session_id
    await until(lambda: ready(vault, card, session))
    if submit:
        assert (await tool(app, session, "card_submit", {"card_id": card, "summary": summary}))["isError"] is False
    fake.reply(session, final or json.dumps({"status": "completed", "summary": summary}))
    return session


async def evaluate(app, fake, vault, card: str, verdict: str, results: dict | None = None, *, record: dict | None = None) -> str:
    """Play the current evaluator: card_set_criterion for each criterion (`record` overrides what MCP gets), then the final JSON."""
    session = vault.read_card(card).current_evaluator
    await until(lambda: ready(vault, card, session))
    results = results or {c.id: "passed" if verdict == "approved" else "failed" for c in vault.read_card(card).criteria}
    criteria = [{"id": cid, "result": result, "evidence": f"{cid} checked: {result}"} for cid, result in results.items()]
    for entry in criteria:
        mcp_entry = (record or {}).get(entry["id"], entry)
        arguments = {"card_id": card, "criterion_id": entry["id"], "result": mcp_entry["result"], "evidence": mcp_entry["evidence"]}
        assert (await tool(app, session, "card_set_criterion", arguments))["isError"] is False
    fake.reply(session, json.dumps({"verdict": verdict, "criteria": criteria, "summary": f"Verdict: {verdict}."}))
    return session


async def finish(app, fake, vault, card: str, n: int = 1) -> None:
    """One approved cycle: the generator submits, the n-th evaluator approves, the card reaches Done."""
    await generate(app, fake, vault, card)
    await assigned(app, vault, card, "evaluator", n)
    await evaluate(app, fake, vault, card, "approved")
    await until(lambda: vault.read_card(card).column == "done")


def unstamped(text: str) -> str:
    return re.sub(r"updated_at: .*", "updated_at: -", text)


def columns(vault) -> dict[str, str]:
    return {card.id: card.column for card in vault.list_cards()}


def card_events(app, kind: str) -> list[str]:
    return [e.card for e in app.state.published if e.kind == kind]


def session_creations(fake, app, agent: str) -> list[dict]:
    agent_id = app.state.omnigent.agent_ids[agent]
    return [r.json for r in fake.calls("POST", "/v1/sessions") if r.json["agent_id"] == agent_id]


def card_emails(sink) -> list[str]:
    return [m["Subject"] for m in sink.messages if " CARD-" in m["Subject"]]


def commit_in(worktree, path: str, text: str, message: str) -> None:
    (worktree / path).write_text(text)
    out(worktree, "add", "-A")
    out(worktree, "-c", "user.name=Generator", "-c", "user.email=gen@localhost", "commit", "-q", "-m", message)


def working(fake) -> list[str]:
    """Sessions working in the fake Omnigent: running and not waiting for the user."""
    return [sid for sid, s in fake.sessions.items() if s.get("status") == "running" and not s.get("pending_elicitations")]


# --- Final JSON -------------------------------------------------------------------


def test_the_final_json_is_parsed_bare_fenced_or_inside_prose():
    payload = {"status": "completed", "summary": "Done."}
    assert parse_final_json(json.dumps(payload)) == payload
    assert parse_final_json(f"```json\n{json.dumps(payload)}\n```") == payload
    assert parse_final_json(f"All set.\n\n```\n{json.dumps(payload)}\n```\n") == payload
    assert parse_final_json(f"Here it is: {json.dumps(payload)}") == payload
    assert parse_final_json("I am still working on it.") is None
    assert parse_final_json("[1, 2]") is None and parse_final_json(None) is None


# --- Dispatch and the agent-slot limit ----------------------------------------------


def test_dag_a_and_c_enter_executing_together_and_b_only_after_a_is_done(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            a, c = await assigned(app, vault, "CARD-01"), await assigned(app, vault, "CARD-03")
            assert card_events(app, "card_dispatched") == ["CARD-01", "CARD-03"]  # together, in the reconciliation after the approval
            assert columns(vault) == {"CARD-01": "executing", "CARD-02": "backlog", "CARD-03": "executing"}

            # A new generator session per card, in the card worktree, owning the card in its first message.
            git = app.state.registry.gits[PROJECT]
            for card, session in (("CARD-01", a), ("CARD-03", c)):
                worktree = git.card_worktree(1, card)
                assert fake.sessions[session]["agent_id"] == app.state.omnigent.agent_ids[GENERATOR]
                assert fake.sessions[session]["workspace"] == str(worktree.resolve())
                assert fake.sessions[session]["labels"] == {LABEL_KEY: f"{PROJECT}/PLAN-001/{card}"}
                assert (vault.read_card(card).generator_session_id, vault.read_card(card).branch) == (session, f"omnimaestro/plan-001-card-{card[-2:]}")
                assert not (worktree / ".omnimaestro").exists()
                expected = generator_message(app.state.registry.projects[PROJECT], vault, card, worktree)
                assert list(map(unstamped, messages(fake, session))) == [unstamped(expected)]

            await generate(app, fake, vault, "CARD-01")
            evaluator = await assigned(app, vault, "CARD-01", "evaluator")
            assert columns(vault)["CARD-02"] == "backlog"  # A is only in Reviewing
            worktree = git.card_worktree(1, "CARD-01")
            assert fake.sessions[evaluator]["workspace"] == str(worktree.resolve())
            assert messages(fake, evaluator) == [evaluator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree)]
            await evaluate(app, fake, vault, "CARD-01", "approved")
            b = await assigned(app, vault, "CARD-02")
            assert columns(vault) == {"CARD-01": "done", "CARD-02": "executing", "CARD-03": "executing"}  # B does not wait for C
            events = [(e.kind, e.card) for e in app.state.published]
            assert events.index(("card_done", "CARD-01")) < events.index(("card_dispatched", "CARD-02"))
            assert len({a, b, c}) == 3

    asyncio.run(scenario())


def test_with_one_agent_slot_backlog_retry_plan_creation_spec_approval_and_a_held_answer_never_run_two_sessions(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            engine, samples = app.state.engine, []

            async def monitor():
                while True:
                    samples.append((len(working(fake)), engine.active_sessions()))
                    await asyncio.sleep(0.005)

            watch = asyncio.create_task(monitor())
            vault = await to_backlog(app, fake)
            a = await assigned(app, vault, "CARD-01")
            assert card_events(app, "card_dispatched") == ["CARD-01"]  # one slot: C waits

            second = await engine.create_plan(PROJECT, "Second", "Another Plan.")
            await asyncio.sleep(0.3)
            assert second.read_spec().session_id is None  # the new Plan's specifier waits for the slot

            # A's question frees the slot: C (older Plan than the second one) takes it; the answer is held.
            fake.sessions[a]["pending_elicitations"].append(QUESTION)
            c = await assigned(app, vault, "CARD-03")
            await engine.answer(PROJECT, 1, "CARD-01", action="accept")
            card = vault.read_card("CARD-01")
            assert (card.attention, [h.elicitation_id for h in card.held_answers]) == ("none", [QUESTION["elicitation_id"]])  # waiting for a slot

            # C never ends a turn with its final JSON: re-prompted twice, then blocked; its slot goes to the held answer.
            for attempt in (1, 2, 3):
                await until(lambda: ready(vault, "CARD-03", c))
                fake.reply(c, f"Still thinking ({attempt}).")
                if attempt < 3:
                    await until(lambda: len(messages(fake, c)) == attempt + 1)
            await until(lambda: vault.read_card("CARD-03").attention == "blocked")
            await until(lambda: "answer_delivered" in kinds(app))
            assert fake.sessions[a]["pending_elicitations"] == [] and second.read_spec().session_id is None

            await until(lambda: "session_interrupted" in kinds(app))
            await engine.retry(PROJECT, 1, "CARD-03", "Answer with the JSON.")
            assert vault.read_card("CARD-03").awaiting_slot  # a slot is needed again

            await finish(app, fake, vault, "CARD-01")
            await assigned(app, vault, "CARD-02")  # B (card 02) before the retried C, both before the second Plan
            assert vault.read_card("CARD-03").awaiting_slot and second.read_spec().session_id is None
            await finish(app, fake, vault, "CARD-02")
            await until(lambda: not vault.read_card("CARD-03").awaiting_slot)
            await finish(app, fake, vault, "CARD-03")

            specifier = await briefed(second, "SPEC")
            assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
            fake.reply(specifier, "SPEC submitted.")
            await engine.approve(PROJECT, 2, "SPEC")
            planner = await briefed(second, "PLAN")
            watch.cancel()
            assert fake.sessions[planner]["status"] == "running"
            assert len(samples) > 100
            assert max(n for n, _ in samples) == 1 and max(active for _, active in samples) == 1
            assert card_events(app, "card_dispatched") == ["CARD-01", "CARD-03", "CARD-02"] and card_events(app, "card_resumed") == ["CARD-03"]

    asyncio.run(scenario())


def test_a_pending_question_frees_the_slot_and_the_held_answer_goes_before_any_new_session(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            a = await assigned(app, vault, "CARD-01")
            fake.sessions[a]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            assert engine.active_sessions() <= 1
            c = await assigned(app, vault, "CARD-03")  # the freed slot
            assert vault.read_card("CARD-01").column == "executing"

            await engine.answer(PROJECT, 1, "CARD-01", action="accept")
            second = await engine.create_plan(PROJECT, "Second", "Another Plan.")  # a new session waits too
            await asyncio.sleep(0.3)
            assert fake.sessions[a]["pending_elicitations"] == [QUESTION]  # held: no slot

            await finish(app, fake, vault, "CARD-03")  # the slot opens
            await until(lambda: "answer_delivered" in kinds(app))
            sessions = len(fake.calls("POST", "/v1/sessions"))
            assert fake.sessions[a]["pending_elicitations"] == []
            events = [(e.kind, e.card) for e in app.state.published]
            done = events.index(("card_done", "CARD-03"))
            assert ("answer_delivered", "CARD-01") in events[done:] and "session_started" not in [k for k, _ in events[done:]]
            await asyncio.sleep(0.3)
            assert len(fake.calls("POST", "/v1/sessions")) == sessions and second.read_spec().session_id is None  # A works again
            assert vault.read_card("CARD-01").attention == "none" and engine.active_sessions() == 1
            assert c not in working(fake)

    asyncio.run(scenario())


# --- Iterations -------------------------------------------------------------------


def test_a_rejection_then_an_approval_reuses_the_generator_creates_two_evaluators_and_ends_done_with_iteration_1(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            await generate(app, fake, vault, "CARD-01", "First try.")
            first = await assigned(app, vault, "CARD-01", "evaluator")
            assert vault.read_card("CARD-01").column == "reviewing"
            await evaluate(app, fake, vault, "CARD-01", "rejected", {"C1": "passed", "C2": "failed"})
            await until(lambda: len(messages(fake, generator)) == 2)

            card = vault.read_card("CARD-01")
            assert (card.column, card.iteration, card.attention) == ("executing", 1, "none")
            assert [(c.id, c.result, c.evidence) for c in card.criteria] == [("C1", "passed", "C1 checked: passed"), ("C2", "failed", "C2 checked: failed")]
            instructions = messages(fake, generator)[-1]
            assert instructions == rejection_message(card, [card.criteria[1]], "Verdict: rejected.")
            assert "- C2: A is tested\n  - Evidence: C2 checked: failed" in instructions and "C1" not in instructions
            assert "iteration 2 of at most 3" in instructions

            await generate(app, fake, vault, "CARD-01", "Second try.")
            second = await assigned(app, vault, "CARD-01", "evaluator", 2)
            assert [c.result for c in vault.read_card("CARD-01").criteria] == [None, None]  # the new evaluation starts clean
            assert fake.sessions[second]["agent_id"] == app.state.omnigent.agent_ids[EVALUATOR]
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await until(lambda: vault.read_card("CARD-01").column == "done")
            await until(lambda: len(card_emails(smtp_sink)) == 1)

            card = vault.read_card("CARD-01")
            assert (card.generator_session_id, card.evaluator_session_ids, card.iteration) == (generator, [first, second], 1)
            assert first != second and len(messages(fake, generator)) == 2
            assert len(session_creations(fake, app, GENERATOR)) == 2  # CARD-01 and CARD-03, none for the second iteration
            assert len(session_creations(fake, app, EVALUATOR)) == 2
            assert [(e.iteration, e.kind, e.verdict, e.text) for e in card.log] == [
                (0, "generator", None, "First try."), (0, "evaluator", "rejected", "Verdict: rejected."),
                (1, "generator", None, "Second try."), (1, "evaluator", "approved", "Verdict: approved."),
            ]
            assert card_emails(smtp_sink) == [f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 done: A"]
            await until(lambda: out(project, "log", "-2", "--format=%s", "omnimaestro/plan-001").splitlines() == ["PLAN-001: CARD-01 done", "PLAN-001: CARD-01 merged"])
            await until(lambda: not vault.read_card("CARD-01").owed)
            assert kinds(app).count("card_rejected") == 1

    asyncio.run(scenario())


def test_three_rejections_block_the_card_with_one_email_and_retry_resets_iteration(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            for n in (1, 2, 3):
                await generate(app, fake, vault, "CARD-01", f"Try {n}.")
                await assigned(app, vault, "CARD-01", "evaluator", n)
                await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await until(lambda: len(card_emails(smtp_sink)) == 1)

            card = vault.read_card("CARD-01")
            reason = "3 iterations without approval; in the last one the evaluator rejected the card."
            assert (card.column, card.iteration, card.log[-1].kind, card.log[-1].text) == ("reviewing", 3, "blocked", reason)
            assert len(messages(fake, generator)) == 3  # nothing sent after the third rejection
            [email] = [m for m in smtp_sink.messages if " CARD-" in m["Subject"]]
            assert email["Subject"] == f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A" and reason in email.get_content()
            await until(lambda: out(project, "log", "-1", "--format=%s", "omnimaestro/plan-001") == "PLAN-001: CARD-01 blocked")
            assert kinds(app).count("card_blocked") == 1
            await until(lambda: "session_interrupted" in kinds(app))
            assert engine.active_sessions() == 1  # only CARD-03: a blocked card frees its slot once its interrupt is confirmed

            assert api_detail(app.state, PROJECT, 1, "CARD-01")["retry_to"] == "executing"  # blocked in Reviewing after a rejection
            with pytest.raises(EngineError, match="not blocked"):
                await engine.retry(PROJECT, 1, "CARD-03")
            await engine.retry(PROJECT, 1, "CARD-01", "  Use the other approach.  ")
            card = vault.read_card("CARD-01")
            assert (card.column, card.iteration, card.attention, card.generator_session_id) == ("executing", 0, "none", generator)  # before any delivery
            await until(lambda: ready(vault, "CARD-01", generator))
            assert messages(fake, generator)[-1] == retry_message(card, "Use the other approach.")
            assert "## Instructions from the user\n\nUse the other approach." in messages(fake, generator)[-1]
            await finish(app, fake, vault, "CARD-01", n=4)
            assert vault.read_card("CARD-01").iteration == 0
            assert [e.data["to"] for e in app.state.published if e.kind == "card_retried"] == ["executing"]
            await until(lambda: len(card_emails(smtp_sink)) == 2)  # blocked + done

    asyncio.run(scenario())


def test_a_merge_conflict_sends_the_card_back_with_the_rebase_instruction_and_counts_an_iteration(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            git = app.state.registry.gits[PROJECT]
            a, _ = await assigned(app, vault, "CARD-01"), await assigned(app, vault, "CARD-03")
            commit_in(git.card_worktree(1, "CARD-01"), "code.txt", "line 1 from A\n", "A")
            commit_in(git.card_worktree(1, "CARD-03"), "code.txt", "line 1 from C\n", "C")
            await finish(app, fake, vault, "CARD-03")  # C is merged first

            await generate(app, fake, vault, "CARD-01")
            await assigned(app, vault, "CARD-01", "evaluator")
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await until(lambda: len(messages(fake, a)) == 2)
            card = vault.read_card("CARD-01")
            assert (card.column, card.iteration, card.attention) == ("executing", 1, "none")
            instructions = messages(fake, a)[-1]
            assert instructions == rebase_message(vault, card, ("code.txt",))
            assert "- code.txt" in instructions and "`git rebase omnimaestro/plan-001`" in instructions and "iteration 2 of at most 3" in instructions
            plan_worktree = git.plan_worktree(1)
            assert "merging" not in out(plan_worktree, "status").lower()  # the Plan worktree is left as it was
            assert (plan_worktree / "code.txt").read_text() == "line 1 from C\n"
            assert card_events(app, "card_merge_conflict") == ["CARD-01"]

            # The generator rebases onto the Plan branch and resolves the conflict.
            worktree = git.card_worktree(1, "CARD-01")
            out(worktree, "reset", "-q", "--hard", "omnimaestro/plan-001")
            commit_in(worktree, "a.txt", "A\n", "A, rebased")
            await finish(app, fake, vault, "CARD-01", n=2)
            assert vault.read_card("CARD-01").iteration == 1
            assert (plan_worktree / "a.txt").read_text() == "A\n"

    asyncio.run(scenario())


def test_a_final_json_diverging_from_the_mcp_calls_prevails_and_is_logged(project, fake, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)

    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")

            # A turn that ends in prose does not move the card: the generator is asked for its final JSON again.
            fake.reply(generator, "I am still working on it.")
            await until(lambda: len(messages(fake, generator)) == 2)
            assert messages(fake, generator)[-1].startswith("# Omnimaestro: final answer missing") and vault.read_card("CARD-01").column == "executing"

            # The generator: card_submit and the (fenced) final JSON disagree.
            await until(lambda: ready(vault, "CARD-01", generator))
            await tool(app, generator, "card_submit", {"card_id": "CARD-01", "summary": "MCP summary."})
            final = "```json\n" + json.dumps({"status": "completed", "summary": "JSON summary."}) + "\n```"
            await generate(app, fake, vault, "CARD-01", submit=False, final=final)
            await assigned(app, vault, "CARD-01", "evaluator")
            card = vault.read_card("CARD-01")
            assert [(e.kind, e.text) for e in card.log] == [("generator", "JSON summary.")]  # replaced, not duplicated
            assert "the card_submit summary differs: 'MCP summary.'" in caplog.text

            # The evaluator: MCP recorded C2 passed, the final JSON says failed (and C1 has other evidence).
            record = {"C1": {"result": "passed", "evidence": "looked fine"}, "C2": {"result": "passed", "evidence": "C2 checked: passed"}}
            await evaluate(app, fake, vault, "CARD-01", "rejected", {"C1": "passed", "C2": "failed"}, record=record)
            await until(lambda: vault.read_card("CARD-01").column == "executing")
            card = vault.read_card("CARD-01")
            assert [(c.id, c.result, c.evidence) for c in card.criteria] == [("C1", "passed", "C1 checked: passed"), ("C2", "failed", "C2 checked: failed")]
            assert card.iteration == 1 and card.log[-1].verdict == "rejected"
            assert "C2: card_set_criterion recorded passed, the final JSON says failed" in caplog.text
            assert "C1: the card_set_criterion evidence differs" in caplog.text

            # A final JSON without card_submit still prevails.
            await generate(app, fake, vault, "CARD-01", "Fixed.", submit=False)
            await assigned(app, vault, "CARD-01", "evaluator", 2)
            assert "card_submit was not called" in caplog.text
            assert vault.read_card("CARD-01").log[-1].text == "Fixed."
            assert caplog.text.count("the final JSON prevails") == 4

    asyncio.run(scenario())


# --- Plan completion --------------------------------------------------------------


def test_with_every_card_done_the_push_reaches_the_bare_remote_and_one_pr_holds_the_last_vault_commit(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, vault, "CARD-01")
            await assigned(app, vault, "CARD-03")
            commit_in(app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01"), "a.txt", "A\n", "A")
            await finish(app, fake, vault, "CARD-01")
            await finish(app, fake, vault, "CARD-03")
            await asyncio.sleep(0.3)
            assert app.state.prs.created == []  # B is not done yet
            await assigned(app, vault, "CARD-02")
            await finish(app, fake, vault, "CARD-02")
            await until(lambda: "plan_published" in kinds(app))
            await asyncio.sleep(0.3)  # never a second PR
            return app, vault

    app, vault = asyncio.run(scenario())
    remote = project.parent.parent / "remote.git"
    local = out(project, "rev-parse", "omnimaestro/plan-001")
    assert subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "omnimaestro/plan-001"], capture_output=True, text=True).stdout.strip() == local
    assert out(project, "log", "-1", "--format=%s", local) == "PLAN-001: CARD-02 done"  # the PR holds the last vault commit
    assert out(project, "show", f"{local}:a.txt") == "A"
    assert "column: done" in out(project, "show", f"{local}:.omnimaestro/plans/{vault.path.name}/cards/{vault.card_path('CARD-02').name}")
    [pr] = app.state.prs.created
    assert (pr["head"], pr["base"], pr["title"]) == ("omnimaestro/plan-001", "main", f"PLAN-001: {TITLE}")
    assert pr["body"] == (
        f"# PLAN-001: {TITLE}\n\nCarregar os pedidos.\n\n## Cards\n\n- CARD-01: A\n- CARD-02: B\n- CARD-03: C\n\n"
        "Opened by Omnimaestro: every card was approved by its evaluator and merged into this branch.\n"
    )
    assert [e.data for e in app.state.published if e.kind == "plan_published"] == [{"url": "https://example.test/pr/1"}]
    assert [r["url"] for r in app.state.registry.pr_states.history(vault)] == ["https://example.test/pr/1"]  # recorded: never published again
    assert not vault.pr_path.exists()  # no PR.md
    assert not [e for card in vault.list_cards() for e in card.owed]


# --- Restart ----------------------------------------------------------------------


def test_stopping_with_cards_in_executing_and_restarting_redispatches_each_exactly_once(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            return vault, await assigned(app, vault, "CARD-01"), await assigned(app, vault, "CARD-03")

    vault, a, c = asyncio.run(first_run())
    # While Omnimaestro is down: Omnigent loses A's session, and C's generator ends its turn (nobody sees it).
    del fake.sessions[a]
    fake.reply(c, json.dumps({"status": "completed", "summary": "C built."}))
    before = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            new_a = await assigned(app, vault, "CARD-01")
            evaluator = await assigned(app, vault, "CARD-03", "evaluator")  # the missed turn end, reconciled from the snapshot
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            expected = generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree)
            assert list(map(unstamped, messages(fake, new_a))) == [unstamped(expected)]
            card = vault.read_card("CARD-03")
            assert (card.column, card.generator_session_id, card.log[-1].text) == ("reviewing", c, "C built.")
            await asyncio.sleep(0.5)
            assert len(fake.calls("POST", "/v1/sessions")) - before == 2  # A's new generator + C's evaluator
            assert card_events(app, "card_dispatched") == [] and app.state.engine.hints.watching >= {new_a, evaluator}
            assert fake.sessions[a]["archived"] if a in fake.sessions else True
            return new_a, evaluator

    new_a, evaluator = asyncio.run(second_run())
    assert new_a != a and vault.read_card("CARD-01").generator_session_id == new_a

    async def third_run():
        async with running(project.parent, fake) as app:
            await asyncio.sleep(0.5)
            assert app.state.engine.hints.watching >= {new_a, evaluator}
            assert "session_started" not in kinds(app)

    asyncio.run(third_run())
    assert len(fake.calls("POST", "/v1/sessions")) - before == 2
    assert len(messages(fake, new_a)) == 1 and len(messages(fake, evaluator)) == 1


# --- Further card behaviour; `edge`: races, crashes, injected failures, hardening ---------


REPROMPT = "# Omnimaestro: final answer missing"


def commits(project) -> list[str]:
    return out(project, "log", "--format=%s", "omnimaestro/plan-001").splitlines()


def assert_published_once(project, remote, prs) -> None:
    local = out(project, "rev-parse", "omnimaestro/plan-001")
    assert subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "omnimaestro/plan-001"], capture_output=True, text=True).stdout.strip() == local
    assert [pr["head"] for pr in prs.created] == ["omnimaestro/plan-001"]


async def all_done(app, fake, vault) -> None:
    await assigned(app, vault, "CARD-01")
    await assigned(app, vault, "CARD-03")
    await finish(app, fake, vault, "CARD-01")
    await finish(app, fake, vault, "CARD-03")
    await assigned(app, vault, "CARD-02")
    await finish(app, fake, vault, "CARD-02")


def test_a_turn_without_final_json_is_reprompted_then_blocked_with_the_reason(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            for n in (2, 3):
                await until(lambda: ready(vault, "CARD-01", generator))
                fake.reply(generator, "API Error: 529 Overloaded")
                await until(lambda: len(messages(fake, generator)) == n)
                assert messages(fake, generator)[-1].startswith(REPROMPT) and "no JSON object" in messages(fake, generator)[-1]
            await until(lambda: ready(vault, "CARD-01", generator))
            fake.reply(generator, json.dumps({"status": "failed", "summary": "gave up"}))
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == 'The generator ended 3 turns without the required final JSON: `status` must be "completed".'

            # After a re-prompt, a valid final JSON moves the card on as usual; a failed turn is re-prompted too.
            generator = await assigned(app, vault, "CARD-03")
            await until(lambda: ready(vault, "CARD-03", generator))
            fake.reply(generator, "Calling the API...")
            fake.fail_turn(generator)
            await until(lambda: len(messages(fake, generator)) == 2)
            assert "the turn failed (executor_error)" in messages(fake, generator)[-1]
            await generate(app, fake, vault, "CARD-03")
            await assigned(app, vault, "CARD-03", "evaluator")
            assert vault.read_card("CARD-03").reprompts == 0

    asyncio.run(scenario())


def test_a_final_answer_landing_after_the_idle_status_is_read_without_a_reprompt(project, fake):
    """Claude-native goes idle before its final assistant message is appended (seen live in Phase 14): the engine waits
    for it instead of re-prompting a generator that did answer."""
    async def scenario():
        async with running(project.parent, fake, turn_settle=2.0) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            await until(lambda: ready(vault, "CARD-01", generator))
            fake.reply(generator, json.dumps({"status": "completed", "summary": "Built it."}), answer_late=True)
            await asyncio.sleep(0.5)  # idle, newest item still the brief: several observations happen meanwhile
            fake.land_answer(generator)
            await until(lambda: vault.read_card("CARD-01").column == "reviewing")
            assert len(messages(fake, generator)) == 1 and vault.read_card("CARD-01").reprompts == 0

    asyncio.run(scenario())


@pytest.mark.edge
def test_a_user_chat_during_the_turn_does_not_hide_the_final_json(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            session = fake.sessions[generator]
            await engine.chat(PROJECT, 1, "CARD-01", "FYI: also keep the logs tidy")  # queued during the turn
            chat = session["items"].pop()
            final = {"id": "item_final", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": json.dumps({"status": "completed", "summary": "Built it."})}]}
            session["items"] += [final, chat]
            fake.reply(generator, "Sure, noted.")  # the queued chat is answered after the final JSON
            await assigned(app, vault, "CARD-01", "evaluator")
            assert vault.read_card("CARD-01").log[-1].text == "Built it."

            # A chat answered alone (no final JSON) leaves the card waiting, without a re-prompt.
            c = await assigned(app, vault, "CARD-03")
            await engine.chat(PROJECT, 1, "CARD-03", "How is it going?")
            fake.reply(c, "Fine, still building.")
            await asyncio.sleep(0.4)
            assert len(messages(fake, c)) == 2 and vault.read_card("CARD-03").column == "executing" and vault.read_card("CARD-03").reprompts == 0

    asyncio.run(scenario())


def test_a_stage_timeout_blocks_the_card_but_not_while_a_question_is_pending(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine, now = app.state.engine, [0.0]
            engine.clock = lambda: now[0]  # the stage clocks run on a fake clock: 4 h executing, 1 h reviewing

            async def elapse(hours: float) -> None:
                now[0] += hours * 3600
                await asyncio.sleep(0.3)  # a few ticks

            vault = await to_backlog(app, fake)
            await assigned(app, vault, "CARD-01")
            c = await assigned(app, vault, "CARD-03")
            fake.sessions[c]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_card("CARD-03").attention == "question" and len(card_emails(smtp_sink)) == 1)

            await elapse(4)
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == "Executing exceeded its timeout of 14400 seconds."
            await elapse(10)
            assert vault.read_card("CARD-03").attention == "question"  # suspended while the user is asked
            await engine.answer(PROJECT, 1, "CARD-03", action="accept")
            await until(lambda: "answer_delivered" in kinds(app))
            await elapse(3.9)
            assert vault.read_card("CARD-03").attention == "none"  # the clock runs again, from where it stopped
            await elapse(0.1)
            await until(lambda: vault.read_card("CARD-03").attention == "blocked")

            await engine.retry(PROJECT, 1, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, vault, "CARD-01", "evaluator")
            await elapse(1)
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == "Reviewing exceeded its timeout of 3600 seconds."
            await until(lambda: len(card_emails(smtp_sink)) == 4)
            assert sorted(card_emails(smtp_sink)) == sorted(
                f"[Omnimaestro] {PROJECT} PLAN-001 {subject}" for subject in ("CARD-03: the agent has a question", "CARD-01 blocked: A", "CARD-03 blocked: C", "CARD-01 blocked: A")
            )

    asyncio.run(scenario())


@pytest.mark.edge
def test_session_start_failures_back_off_exponentially_then_block_and_retry_starts_a_new_session(project, fake, smtp_sink, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)

    async def scenario():
        config = {"session_start_attempts": 3, "session_start_base_delay": 0.01, "session_start_backoff_factor": 2.0, "session_start_max_delay": 0.015}
        async with running(project.parent, fake, *smtp_args(smtp_sink), "--max-concurrent-agents", "1", **config) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            fake.reply(specifier, "SPEC submitted.")
            await engine.approve(PROJECT, 1, "SPEC")
            planner = await briefed(vault, "PLAN")
            await mcp(app, planner, "plan_submit", DAG_PLAN)
            fake.reply(planner, "PLAN submitted.")
            before = len(fake.calls("POST", "/v1/sessions"))
            fake.script("POST", "/v1/sessions", 503, {"error": {"code": "unavailable", "message": "runner pool exhausted"}})
            await engine.approve(PROJECT, 1, "PLAN")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await until(lambda: vault.read_card("CARD-03").attention == "blocked")  # the freed slot went to the next card
            await until(lambda: len(card_emails(smtp_sink)) == 2)

            assert len(fake.calls("POST", "/v1/sessions")) - before == 6  # 3 attempts per card
            assert "retrying in 0.01s" in caplog.text and "retrying in 0.015s" in caplog.text  # min(base * 2 ** (attempt - 1), max)
            card = vault.read_card("CARD-01")
            assert card.generator_session_id is None and card.log[-1].kind == "blocked"
            assert card.log[-1].text.startswith("The omnimaestro-generator session could not be started after 3 attempts:") and "503" in card.log[-1].text
            assert card_emails(smtp_sink) == [f"[Omnimaestro] {PROJECT} PLAN-001 {card} blocked: {title}" for card, title in (("CARD-01", "A"), ("CARD-03", "C"))]

            fake.overrides.clear()
            await engine.retry(PROJECT, 1, "CARD-01")
            generator = await assigned(app, vault, "CARD-01")
            await until(lambda: ready(vault, "CARD-01", generator))
            card = vault.read_card("CARD-01")
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            first = generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree)
            assert [unstamped(m) for m in messages(fake, generator)] == [unstamped(first), retry_message(card, None)]
            assert (card.column, card.attention, card.generator_session_id) == ("executing", "none", generator)
            assert vault.read_card("CARD-03").awaiting_slot is False and vault.read_card("CARD-03").attention == "blocked"

    asyncio.run(scenario())


@pytest.mark.edge
def test_a_failed_interrupt_keeps_the_blocked_card_s_slot_until_it_succeeds(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", executing_timeout=0.3, session_start_attempts=1000) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            fake.script("POST", f"/v1/sessions/{generator}/events", 503, {"error": {"code": "unavailable", "message": "busy"}})
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await asyncio.sleep(0.5)
            assert vault.read_card("CARD-03").column == "backlog" and app.state.engine.active_sessions() == 1  # its agent may still run
            fake.overrides.clear()
            await assigned(app, vault, "CARD-03")  # once the interrupt is confirmed
            assert not [e for e in vault.read_card("CARD-01").owed if e.type == "interrupt"] and len(working(fake)) == 1

    asyncio.run(scenario())


@pytest.mark.edge
def test_an_interrupt_never_confirmed_orphans_the_session_frees_the_slot_and_alerts_the_card(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", executing_timeout=0.3, session_start_attempts=3) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            fake.interrupt_settles = False  # acked, never effective: the session keeps running
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await assigned(app, vault, "CARD-03")  # the slot is freed after the attempts
            card = vault.read_card("CARD-01")
            assert not [e for e in card.owed if e.type == "interrupt"]
            assert card.alerts == [f"Session {generator} was not confirmed stopped after 3 interrupt attempts; it is orphaned and no longer holds an agent slot."]
            assert [e.session for e in app.state.published if e.kind == "session_orphaned"] == [generator]
            interrupts = [r for r in fake.calls("POST", f"/v1/sessions/{generator}/events") if r.json.get("type") == "interrupt"]
            assert len(interrupts) == 3

    asyncio.run(scenario())


@pytest.mark.edge
def test_retrying_a_card_whose_evaluator_interrupt_failed_waits_for_a_slot(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", reviewing_timeout=0.3, session_start_attempts=1000) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            await assigned(app, vault, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            evaluator = await assigned(app, vault, "CARD-01", "evaluator")
            fake.script("POST", f"/v1/sessions/{evaluator}/events", 503, {"error": {"code": "unavailable", "message": "busy"}})
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await engine.retry(PROJECT, 1, "CARD-01")  # the evaluator may still run: the new review needs a slot of its own
            await asyncio.sleep(0.4)
            card = vault.read_card("CARD-01")
            assert card.awaiting_slot and [e.data["session_id"] for e in card.owed if e.type == "interrupt"] == [evaluator]
            assert len(started(app, "CARD-01", "evaluator")) == 1 and engine.active_sessions() == 1 and len(working(fake)) == 1
            fake.overrides.clear()
            await assigned(app, vault, "CARD-01", "evaluator", 2)  # once the evaluator's turn is stopped
            assert not [e for e in vault.read_card("CARD-01").owed if e.type == "interrupt"] and len(working(fake)) == 1

    asyncio.run(scenario())


@pytest.mark.edge
def test_a_question_never_unblocks_a_blocked_card_nor_does_a_late_final_json(project, fake):
    async def scenario():
        async with running(project.parent, fake, executing_timeout=0.3) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await until(lambda: any(r.json.get("type") == "interrupt" for r in fake.calls("POST", f"/v1/sessions/{generator}/events")))
            fake.sessions[generator]["pending_elicitations"] = [QUESTION]  # its session still talks
            fake.sessions[generator]["status"] = "running"
            await asyncio.sleep(0.3)
            fake.sessions[generator]["pending_elicitations"] = []
            fake.reply(generator, json.dumps({"status": "completed", "summary": "done late"}))
            await asyncio.sleep(0.4)
            card = vault.read_card("CARD-01")
            assert (card.column, card.attention, card.question) == ("executing", "blocked", None)

    asyncio.run(scenario())


@pytest.mark.edge
def test_the_tick_redispatches_a_card_whose_session_was_deleted_at_runtime_once(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            fake.sessions[generator]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            del fake.sessions[generator]
            new = await assigned(app, vault, "CARD-01", n=2)
            await asyncio.sleep(0.4)
            assert new != generator and started(app, "CARD-01", "generator") == [generator, new]
            assert (vault.read_card("CARD-01").attention, vault.read_card("CARD-01").question) == ("none", None)  # its question went with it
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            assert list(map(unstamped, messages(fake, new))) == [unstamped(generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree))]

    asyncio.run(scenario())


@pytest.mark.edge
def test_a_restart_between_recording_the_generator_and_its_first_message_delivers_the_full_first_message_once(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            client, agent_id = app.state.engine.client, app.state.omnigent.agent_ids[GENERATOR]
            send = client.send_message

            async def hanging(session, text, **kwargs):  # the app stops between recording the session and its first message
                if fake.sessions[session]["agent_id"] == agent_id:
                    await asyncio.Event().wait()
                return await send(session, text, **kwargs)

            client.send_message = hanging
            vault = await to_backlog(app, fake)
            await until(lambda: all(vault.read_card(card).generator_session_id for card in ("CARD-01", "CARD-03")))
            return vault, vault.read_card("CARD-01").generator_session_id

    vault, generator = asyncio.run(first_run())
    assert messages(fake, generator) == []
    sessions = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            assert await assigned(app, vault, "CARD-01") == generator if started(app, "CARD-01", "generator") else True
            await until(lambda: ready(vault, "CARD-01", generator))
            await asyncio.sleep(0.2)
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            assert list(map(unstamped, messages(fake, generator))) == [unstamped(generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree))]
            assert len(fake.calls("POST", "/v1/sessions")) == sessions  # the recorded session is kept
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, vault, "CARD-01", "evaluator")
            assert vault.read_card("CARD-01").column == "reviewing"

    asyncio.run(second_run())


@pytest.mark.edge
def test_a_restart_after_an_approved_verdict_and_before_the_merge_merges_without_a_second_verdict(project, fake):
    def unavailable(*args):
        raise GitError("git merge failed: index.lock exists")

    async def first_run():
        async with running(project.parent, fake, session_start_attempts=1000) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, vault, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            evaluator = await assigned(app, vault, "CARD-01", "evaluator")
            app.state.registry.gits[PROJECT].merge_card = unavailable  # the app stops before the merge succeeds
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await until(lambda: vault.read_card("CARD-01").log[-1].kind == "evaluator")
            await asyncio.sleep(0.2)
            return vault, evaluator

    vault, evaluator = asyncio.run(first_run())
    assert vault.read_card("CARD-01").column == "reviewing"

    async def second_run():
        async with running(project.parent, fake) as app:
            await until(lambda: vault.read_card("CARD-01").column == "done")
            await assigned(app, vault, "CARD-02")
            await asyncio.sleep(0.3)
            assert [(e.kind, e.verdict) for e in vault.read_card("CARD-01").log] == [("generator", None), ("evaluator", "approved")]
            assert vault.read_card("CARD-01").evaluator_session_ids == [evaluator]

    asyncio.run(second_run())
    assert out(project, "log", "-2", "--format=%s", "omnimaestro/plan-001").splitlines() == ["PLAN-001: CARD-01 done", "PLAN-001: CARD-01 merged"]


@pytest.mark.edge
def test_a_transient_git_lock_on_merge_is_retried_without_blocking(project, fake):
    async def scenario():
        async with running(project.parent, fake, session_start_attempts=20, session_start_base_delay=0.05, session_start_max_delay=0.05) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, vault, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, vault, "CARD-01", "evaluator")
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            lock = Path(out(worktree, "rev-parse", "--absolute-git-dir")) / "index.lock"
            lock.write_text("")  # e.g. the user's git holds the Plan worktree index
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await asyncio.sleep(0.3)
            assert vault.read_card("CARD-01").column == "reviewing"
            lock.unlink()
            await until(lambda: vault.read_card("CARD-01").column == "done")
            assert vault.read_card("CARD-01").attention == "none"

    asyncio.run(scenario())


@pytest.mark.edge
def test_the_plan_is_published_only_after_its_owed_done_commit_and_later_commits_are_pushed(project, fake):
    remote = project.parent.parent / "remote.git"

    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            git = app.state.registry.gits[PROJECT]
            commit, flag = git.commit_vault, [True]

            def flaky(plan, name, card_id=None):
                if name == "card_done" and card_id == "CARD-02" and flag:
                    raise GitError("git commit failed: index.lock exists")
                return commit(plan, name, card_id)

            git.commit_vault = flaky
            await all_done(app, fake, vault)
            await asyncio.sleep(0.5)  # several ticks with the last Done commit owed
            assert app.state.prs.created == [] and "PLAN-001: CARD-02 done" not in commits(project)
            flag.clear()
            await until(lambda: "plan_published" in kinds(app))
            assert commits(project)[0] == "PLAN-001: CARD-02 done"
            # A commit made after the PR is pushed by the tick, without a second PR.
            worktree = git.plan_worktree(1)
            (worktree / "notes.md").write_text("late\n")
            out(worktree, "add", "-A")
            out(worktree, "-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-q", "-m", "late commit")
            await until(lambda: subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "omnimaestro/plan-001"], capture_output=True, text=True).stdout.strip()
                        == out(project, "rev-parse", "omnimaestro/plan-001"))
            return app.state.prs

    prs = asyncio.run(scenario())
    assert_published_once(project, remote, prs)


@pytest.mark.edge
def test_a_permanently_failing_email_never_holds_the_commit_push_or_pr(project, fake, smtp_sink):
    remote = project.parent.parent / "remote.git"

    def down(notification):
        raise ConnectionRefusedError(61, "Connection refused (SMTP unreachable)")

    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            app.state.notifier.channels[0].send = down
            vault = await to_backlog(app, fake)
            await all_done(app, fake, vault)
            await until(lambda: "plan_published" in kinds(app))
            assert {f"PLAN-001: {card} done" for card in ("CARD-01", "CARD-02", "CARD-03")} <= set(commits(project))
            assert smtp_sink.messages == [] and all([e for e in vault.read_card(card).owed if e.type == "email"] for card in ("CARD-01", "CARD-02", "CARD-03"))
            return app.state.prs

    prs = asyncio.run(scenario())
    assert_published_once(project, remote, prs)


@pytest.mark.edge
def test_a_plan_whose_publish_failed_is_published_at_the_next_startup_once(project, fake):
    remote = project.parent.parent / "remote.git"

    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            remote.rename(remote.with_suffix(".off"))
            await all_done(app, fake, vault)
            await until(lambda: "plan_publish_failed" in kinds(app))
            assert app.state.prs.created == []

    asyncio.run(first_run())
    remote.with_suffix(".off").rename(remote)

    async def restart():
        async with running(project.parent, fake) as app:
            await until(lambda: "plan_published" in kinds(app))
            await asyncio.sleep(0.3)
            return app.state.prs

    assert_published_once(project, remote, asyncio.run(restart()))

    async def third_run():
        async with running(project.parent, fake) as app:
            await asyncio.sleep(0.3)
            assert "plan_published" not in kinds(app) and "plan_publish_failed" not in kinds(app)
            return app.state.prs

    assert asyncio.run(third_run()).created == []  # recorded: never a second PR


@pytest.mark.edge
def test_an_unreadable_active_card_keeps_its_slot(project, fake):
    async def first_run():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            vault = await to_backlog(app, fake)
            await assigned(app, vault, "CARD-01")
            return vault

    vault = asyncio.run(first_run())
    path = vault.card_path("CARD-01")
    path.write_text(path.read_text().replace("## References", "## Refs"))  # hand edit while its generator runs

    async def restart():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            await asyncio.sleep(0.5)
            assert vault.read_card("CARD-03").column == "backlog" and app.state.engine.active_sessions() == 1

    asyncio.run(restart())


@pytest.mark.edge
def test_a_retry_while_the_generator_interrupt_is_unconfirmed_keeps_its_slot_and_renews_the_message_once_it_stops(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", executing_timeout=0.3, session_start_attempts=1000) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, vault, "CARD-01")
            fake.interrupt_settles = False  # acked; the turn stops only later
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await until(lambda: any(r.json.get("type") == "interrupt" for r in fake.calls("POST", f"/v1/sessions/{generator}/events")))
            engine.config = replace(engine.config, executing_timeout=3600.0)
            sent = len(messages(fake, generator))
            await engine.retry(PROJECT, 1, "CARD-01")
            card = vault.read_card("CARD-01")
            assert not card.awaiting_slot  # its own interrupt still holds the slot
            [owed] = [e.id for e in card.owed if e.type == "message"]
            await asyncio.sleep(0.4)
            assert len(messages(fake, generator)) == sent and vault.read_card("CARD-03").column == "backlog" and engine.active_sessions() == 1
            fake.finish_interrupt(generator)
            await until(lambda: len(messages(fake, generator)) == sent + 1)
            assert messages(fake, generator)[-1] == retry_message(card, None)
            stable_ids = [r.json["data"].get("stable_id") for r in fake.calls("POST", f"/v1/sessions/{generator}/events") if r.json.get("type") == "message"]
            assert stable_ids[-1] != owed  # renewed after the confirmed interrupt
            await asyncio.sleep(0.3)
            assert vault.read_card("CARD-03").column == "backlog"  # one slot, still CARD-01's

    asyncio.run(scenario())
