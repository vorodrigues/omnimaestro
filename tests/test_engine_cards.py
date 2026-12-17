"""Engine, Backlog to Done: dispatch, iterations, merge, blocking, Retry, backoff, timeouts and restart, against the fake Omnigent."""

import asyncio
import json
import logging
import re
import subprocess

import pytest

from fake_omnigent import HOST_ID
from omnimaestro.agent_context import evaluator_message, generator_message, planner_message, rebase_message, rejection_message, retry_message, specifier_message
from omnimaestro.agents import EVALUATOR, GENERATOR, PLANNER, SPECIFIER
from omnimaestro.gitops import GitError
from omnimaestro.engine import EngineError, _set, parse_final_json
from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import OmnigentAPIError
from omnimaestro.vault import LogEntry
from test_gitops import FakePullRequests
from test_engine import (  # noqa: F401 (fixtures)
    DESCRIPTION, PROJECT, SPEC_BODY, TITLE, assigned, assignments, fake, kinds, mcp, messages, out, project, running, smtp_args, tool, until,
)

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


async def to_backlog(app, fake, plan: str = DAG_PLAN):
    """Create a Plan and approve its SPEC and PLAN (the agents end their turns); the Backlog gets dispatched."""
    engine = app.state.engine
    vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
    specifier = vault.read_spec().session_id
    assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
    fake.reply(specifier, "SPEC submitted.")
    await engine.approve(PROJECT, vault.number, "SPEC")
    planner = vault.read_plan().session_id
    assert (await mcp(app, planner, "plan_submit", plan))["isError"] is False
    fake.reply(planner, "PLAN submitted.")
    await engine.approve(PROJECT, vault.number, "PLAN")
    return vault


async def generate(app, fake, vault, card: str, summary: str = "Built it.", *, submit: bool = True, final: str | None = None) -> str:
    """Play the generator: card_submit, then the final JSON. Returns its session."""
    session = vault.read_card(card).generator_session_id
    if submit:
        assert (await tool(app, session, "card_submit", {"card_id": card, "summary": summary}))["isError"] is False
    fake.reply(session, final or json.dumps({"status": "completed", "summary": summary}))
    return session


async def evaluate(app, fake, vault, card: str, verdict: str, results: dict | None = None, *, record: dict | None = None) -> str:
    """Play the evaluator: card_set_criterion for each criterion (`record` overrides what MCP gets), then the final JSON."""
    session = vault.read_card(card).evaluator_session_ids[-1]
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
    await assigned(app, card, "evaluator", n)
    await evaluate(app, fake, vault, card, "approved")
    await until(lambda: vault.read_card(card).column == "done")


def unstamped(text: str) -> str:
    """The embedded card file's `updated_at` changes when the delivery is recorded right after the send."""
    return re.sub(r"updated_at: .*", "updated_at: -", text)


def columns(vault) -> dict[str, str]:
    return {card.id: card.column for card in vault.list_cards()}


def card_events(app, kind: str) -> list[str]:
    return [e.card for e in app.state.published if e.kind == kind]


def session_creations(fake, app, agent: str) -> list[dict]:
    agent_id = app.state.omnigent.agent_ids[agent]
    return [r.json for r in fake.calls("POST", "/v1/sessions") if r.json["agent_id"] == agent_id]


def card_emails(sink) -> list[str]:
    """Subjects of the card emails (the SPEC/PLAN submitted ones aside)."""
    return [m["Subject"] for m in sink.messages if " CARD-" in m["Subject"]]


def commit_in(worktree, path: str, text: str, message: str) -> None:
    (worktree / path).write_text(text)
    out(worktree, "add", "-A")
    out(worktree, "-c", "user.name=Generator", "-c", "user.email=gen@localhost", "commit", "-q", "-m", message)


# --- Final JSON -------------------------------------------------------------------


def test_the_final_json_is_parsed_bare_fenced_or_inside_prose():
    payload = {"status": "completed", "summary": "Done."}
    assert parse_final_json(json.dumps(payload)) == payload
    assert parse_final_json(f"```json\n{json.dumps(payload)}\n```") == payload
    assert parse_final_json(f"All set.\n\n```\n{json.dumps(payload)}\n```\n") == payload
    assert parse_final_json(f"Here it is: {json.dumps(payload)}") == payload
    assert parse_final_json("I am still working on it.") is None
    assert parse_final_json("[1, 2]") is None and parse_final_json(None) is None


# --- Dispatch ---------------------------------------------------------------------


def test_dag_a_and_c_enter_executing_together_and_b_only_after_a_is_done(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            a, c = await assigned(app, "CARD-01"), await assigned(app, "CARD-03")
            assert card_events(app, "card_dispatched") == ["CARD-01", "CARD-03"]  # one dispatch, on PLAN approval
            assert columns(vault) == {"CARD-01": "executing", "CARD-02": "backlog", "CARD-03": "executing"}

            # A new generator session per card, in the card worktree, owning the card before its first message.
            git = app.state.registry.gits[PROJECT]
            for card, session in (("CARD-01", a), ("CARD-03", c)):
                worktree = git.card_worktree(1, card)
                assert fake.sessions[session]["agent_id"] == app.state.omnigent.agent_ids[GENERATOR]
                assert fake.sessions[session]["workspace"] == str(worktree.resolve())
                assert (vault.read_card(card).generator_session_id, vault.read_card(card).branch) == (session, f"omnimaestro/plan-001-card-{card[-2:]}")
                assert list(map(unstamped, messages(fake, session))) == [unstamped(generator_message(app.state.registry.projects[PROJECT], vault, card, worktree))]

            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
            assert columns(vault)["CARD-02"] == "backlog"  # A is only in Reviewing
            await evaluate(app, fake, vault, "CARD-01", "approved")
            b = await assigned(app, "CARD-02")
            assert columns(vault) == {"CARD-01": "done", "CARD-02": "executing", "CARD-03": "executing"}  # B does not wait for C
            events = [(e.kind, e.card) for e in app.state.published]
            assert events.index(("card_done", "CARD-01")) < events.index(("card_dispatched", "CARD-02"))
            assert len({a, b, c}) == 3

    asyncio.run(scenario())


def test_with_max_concurrent_agents_1_there_is_never_more_than_one_active_session(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            engine, samples = app.state.engine, []

            async def monitor():
                while True:
                    running_sessions = [sid for sid, s in fake.sessions.items() if s.get("status") == "running"]
                    samples.append((len(running_sessions), engine.active_sessions()))
                    await asyncio.sleep(0.005)

            watch = asyncio.create_task(monitor())
            vault = await to_backlog(app, fake)
            for card in ("CARD-01", "CARD-02", "CARD-03"):  # B is eligible before C once A is done: card number order
                await assigned(app, card)
                assert [c for c, column in columns(vault).items() if column in ("executing", "reviewing")] == [card]
                await finish(app, fake, vault, card)
            watch.cancel()
            assert card_events(app, "card_dispatched") == ["CARD-01", "CARD-02", "CARD-03"]
            assert len(samples) > 100
            assert max(running for running, _ in samples) == 1 and max(active for _, active in samples) == 1

    asyncio.run(scenario())


# --- Iterations -------------------------------------------------------------------


def test_a_rejection_then_an_approval_reuses_the_generator_creates_two_evaluators_and_ends_done_with_iteration_1(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01", "First try.")
            first = await assigned(app, "CARD-01", "evaluator")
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
            second = await assigned(app, "CARD-01", "evaluator", 2)
            assert [c.result for c in vault.read_card("CARD-01").criteria] == [None, None]  # the new evaluation starts clean
            assert fake.sessions[second]["agent_id"] == app.state.omnigent.agent_ids[EVALUATOR]
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await until(lambda: vault.read_card("CARD-01").column == "done")
            await until(lambda: len(card_emails(smtp_sink)) == 1)

            card = vault.read_card("CARD-01")
            assert (card.generator_session_id, card.evaluator_session_ids, card.iteration) == (generator, [first, second], 1)
            assert first != second and len(messages(fake, generator)) == 2
            assert len(session_creations(fake, app, GENERATOR)) == 2  # CARD-01 and CARD-03, none for the second iteration
            assert [(e.iteration, e.kind, e.verdict, e.text) for e in card.log] == [
                (0, "generator", None, "First try."), (0, "evaluator", "rejected", "Verdict: rejected."),
                (1, "generator", None, "Second try."), (1, "evaluator", "approved", "Verdict: approved."),
            ]
            assert card_emails(smtp_sink) == [f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 done: A"]
            await until(lambda: out(project, "log", "-2", "--format=%s", "omnimaestro/plan-001").splitlines() == ["PLAN-001: CARD-01 done", "PLAN-001: CARD-01 merged"])
            assert kinds(app).count("card_rejected") == 1

    asyncio.run(scenario())


def test_three_rejections_block_the_card_with_one_email_and_retry_resets_iteration(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            for n in (1, 2, 3):
                await generate(app, fake, vault, "CARD-01", f"Try {n}.")
                await assigned(app, "CARD-01", "evaluator", n)
                await evaluate(app, fake, vault, "CARD-01", "rejected")
                if n < 3:
                    await until(lambda: len(messages(fake, generator)) == n + 1)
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
            assert engine.active_sessions() == 1  # only CARD-03: a blocked card frees its slot

            with pytest.raises(EngineError, match="not blocked"):
                await engine.retry(PROJECT, 1, "CARD-03")
            await engine.retry(PROJECT, 1, "CARD-01", "  Use the other approach.  ")
            await until(lambda: vault.read_card("CARD-01").pending_message is None)  # delivered in the background
            card = vault.read_card("CARD-01")
            assert (card.column, card.iteration, card.attention, card.generator_session_id) == ("executing", 0, "none", generator)
            assert messages(fake, generator)[-1] == retry_message(card, "Use the other approach.")
            assert "## Instructions from the user\n\nUse the other approach." in messages(fake, generator)[-1]
            await finish(app, fake, vault, "CARD-01", n=4)
            assert vault.read_card("CARD-01").iteration == 0
            assert kinds(app).count("card_retried") == 1
            await until(lambda: len(card_emails(smtp_sink)) == 2)  # blocked + done

    asyncio.run(scenario())


def test_a_merge_conflict_sends_the_card_back_with_the_rebase_instruction_and_counts_an_iteration(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            git = app.state.registry.gits[PROJECT]
            a, _ = await assigned(app, "CARD-01"), await assigned(app, "CARD-03")
            commit_in(git.card_worktree(1, "CARD-01"), "code.txt", "line 1 from A\n", "A")
            commit_in(git.card_worktree(1, "CARD-03"), "code.txt", "line 1 from C\n", "C")
            await finish(app, fake, vault, "CARD-03")  # C is merged first

            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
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
    caplog.set_level(logging.INFO, logger="omnimaestro.engine")

    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")

            # A turn that ends in prose does not move the card: the generator is asked for its final JSON again.
            fake.reply(generator, "I am still working on it.")
            await until(lambda: len(messages(fake, generator)) == 2)
            assert messages(fake, generator)[-1].startswith("# Omnimaestro: final answer missing") and vault.read_card("CARD-01").column == "executing"
            await app.state.engine.chat(PROJECT, 1, "CARD-01", "Please finish the card.")

            # The generator: card_submit and the (fenced) final JSON disagree.
            await tool(app, generator, "card_submit", {"card_id": "CARD-01", "summary": "MCP summary."})
            final = "```json\n" + json.dumps({"status": "completed", "summary": "JSON summary."}) + "\n```"
            await generate(app, fake, vault, "CARD-01", submit=False, final=final)
            await assigned(app, "CARD-01", "evaluator")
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
            await until(lambda: len(messages(fake, generator)) == 4)  # first message, re-prompt, chat, rejection
            await generate(app, fake, vault, "CARD-01", "Fixed.", submit=False)
            await assigned(app, "CARD-01", "evaluator", 2)
            assert "card_submit was not called" in caplog.text
            assert vault.read_card("CARD-01").log[-1].text == "Fixed."
            assert caplog.text.count("the final JSON prevails") == 4

    asyncio.run(scenario())


# --- Plan completion --------------------------------------------------------------


def test_with_every_card_done_the_plan_is_pushed_to_the_bare_remote_and_exactly_one_pr_is_opened(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await assigned(app, "CARD-03")
            commit_in(app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01"), "a.txt", "A\n", "A")
            await finish(app, fake, vault, "CARD-01")
            await finish(app, fake, vault, "CARD-03")
            assert app.state.prs.created == []  # B is not done yet
            await assigned(app, "CARD-02")
            await finish(app, fake, vault, "CARD-02")
            await until(lambda: "plan_published" in kinds(app))
            return app, vault

    app, vault = asyncio.run(scenario())
    remote = project.parent.parent / "remote.git"
    local = out(project, "rev-parse", "omnimaestro/plan-001")
    assert subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "omnimaestro/plan-001"], capture_output=True, text=True).stdout.strip() == local
    assert out(project, "show", f"{local}:a.txt") == "A"
    [pr] = app.state.prs.created
    assert (pr["head"], pr["base"], pr["title"]) == ("omnimaestro/plan-001", "main", f"PLAN-001: {TITLE}")
    assert pr["body"] == (
        f"# PLAN-001: {TITLE}\n\nCarregar os pedidos.\n\n## Cards\n\n- CARD-01: A\n- CARD-02: B\n- CARD-03: C\n\n"
        "Opened by Omnimaestro: every card was approved by its evaluator and merged into this branch.\n"
    )
    assert [e.data for e in app.state.published if e.kind == "plan_published"] == [{"url": "https://example.test/pr/1"}]
    assert vault.pull_request() == "https://example.test/pr/1"  # recorded: never published again
    assert out(vault.path, "status", "--porcelain") == f"?? {vault.pr_path.relative_to(app.state.registry.gits[PROJECT].plan_worktree(1))}"


# --- Failures: backoff, timeouts --------------------------------------------------


def test_session_start_failures_back_off_exponentially_then_block_and_retry_starts_a_new_session(project, fake, smtp_sink, caplog):
    caplog.set_level(logging.WARNING, logger="omnimaestro.engine")

    async def scenario():
        config = {"session_start_attempts": 3, "session_start_base_delay": 0.01, "session_start_backoff_factor": 2.0, "session_start_max_delay": 0.015}
        async with running(project.parent, fake, *smtp_args(smtp_sink), "--max-concurrent-agents", "1", **config) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            fake.reply(vault.read_spec().session_id, "SPEC submitted.")
            await engine.approve(PROJECT, 1, "SPEC")
            await mcp(app, vault.read_plan().session_id, "plan_submit", DAG_PLAN)
            fake.reply(vault.read_plan().session_id, "PLAN submitted.")
            before = len(fake.calls("POST", "/v1/sessions"))
            fake.script("POST", "/v1/sessions", 503, {"error": {"code": "unavailable", "message": "runner pool exhausted"}})
            await engine.approve(PROJECT, 1, "PLAN")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await until(lambda: vault.read_card("CARD-03").column == "executing")  # the freed slot goes to the next card
            await until(lambda: vault.read_card("CARD-03").attention == "blocked")
            await until(lambda: len(card_emails(smtp_sink)) == 2)

            assert len(fake.calls("POST", "/v1/sessions")) - before == 6  # 3 attempts per card
            assert "retrying in 0.01s" in caplog.text and "retrying in 0.015s" in caplog.text  # min(base * 2 ** (attempt - 1), max)
            card = vault.read_card("CARD-01")
            assert card.generator_session_id is None and card.log[-1].kind == "blocked"
            assert card.log[-1].text.startswith("The omnimaestro-generator session could not be started after 3 attempts: Omnigent POST /v1/sessions failed with 503")
            assert card_emails(smtp_sink) == [f"[Omnimaestro] {PROJECT} PLAN-001 {card} blocked: {title}" for card, title in (("CARD-01", "A"), ("CARD-03", "C"))]

            fake.overrides.clear()
            await engine.retry(PROJECT, 1, "CARD-01")
            generator = await assigned(app, "CARD-01")
            card = vault.read_card("CARD-01")
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            first = generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree)
            # The pending message is cleared after the send: only `updated_at` of the embedded card may differ.
            assert list(map(unstamped, messages(fake, generator))) == [unstamped(first + "\n" + retry_message(card, None))]
            assert (card.column, card.attention, card.generator_session_id) == ("executing", "none", generator)

    asyncio.run(scenario())


def test_a_stage_timeout_blocks_the_card_but_not_while_a_question_is_pending(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink), executing_timeout=0.6, reviewing_timeout=0.6) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            c = await assigned(app, "CARD-03")
            question = {"elicitation_id": "elicit_claude_c", "params": {"mode": "form", "message": "Allow Bash?", "tool_name": "Bash"}}
            fake.sessions[c]["pending_elicitations"].append(question)
            await until(lambda: vault.read_card("CARD-03").attention == "question")

            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == "Executing exceeded its timeout of 0.6 seconds."
            await asyncio.sleep(0.8)
            assert vault.read_card("CARD-03").attention == "question"  # the timer re-armed while the user is asked
            await engine.answer(PROJECT, 1, "CARD-03", action="accept")
            await until(lambda: vault.read_card("CARD-03").attention == "blocked")

            await engine.retry(PROJECT, 1, "CARD-01")
            await until(lambda: vault.read_card("CARD-01").pending_message is None)
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == "Reviewing exceeded its timeout of 0.6 seconds."
            await until(lambda: len(card_emails(smtp_sink)) == 4)
            assert card_emails(smtp_sink) == [
                f"[Omnimaestro] {PROJECT} PLAN-001 {subject}" for subject in ("CARD-03: the agent has a question", "CARD-01 blocked: A", "CARD-03 blocked: C", "CARD-01 blocked: A")
            ]

    asyncio.run(scenario())


# --- Restart ----------------------------------------------------------------------


def test_stopping_with_cards_in_executing_and_restarting_redispatches_each_exactly_once(project, fake, caplog):
    caplog.set_level(logging.INFO, logger="omnimaestro.engine")

    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            return vault, await assigned(app, "CARD-01"), await assigned(app, "CARD-03")

    vault, a, c = asyncio.run(first_run())
    # While Omnimaestro is down: Omnigent loses A's session, and C's generator ends its turn (nobody sees it).
    del fake.sessions[a]
    fake.reply(c, json.dumps({"status": "completed", "summary": "C built."}))
    before = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            new_a = await assigned(app, "CARD-01")
            evaluator = await assigned(app, "CARD-03", "evaluator")  # the missed turn end, reconciled from the snapshot
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            assert list(map(unstamped, messages(fake, new_a))) == [unstamped(generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree))]
            card = vault.read_card("CARD-03")
            assert (card.column, card.generator_session_id, card.log[-1].text) == ("reviewing", c, "C built.")
            await engine.start()  # reconciliation is idempotent
            await asyncio.sleep(0.3)
            assert len(fake.calls("POST", "/v1/sessions")) - before == 2  # A's new generator + C's evaluator
            assert card_events(app, "card_dispatched") == [] and engine.watcher.watching >= {new_a, evaluator}
            return new_a, evaluator

    new_a, evaluator = asyncio.run(second_run())
    assert new_a != a and vault.read_card("CARD-01").generator_session_id == new_a

    async def third_run():
        async with running(project.parent, fake) as app:
            await asyncio.sleep(0.3)
            assert app.state.engine.watcher.watching >= {new_a, evaluator}
            assert "card_assigned" not in kinds(app)

    asyncio.run(third_run())
    assert len(fake.calls("POST", "/v1/sessions")) - before == 2
    assert caplog.text.count("without a live session; redispatching it") == 1


def test_a_session_whose_runner_went_offline_is_relaunched_not_redispatched(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake, plan=DAG_PLAN)
            await assigned(app, "CARD-03")
            return vault, await assigned(app, "CARD-01")

    vault, a = asyncio.run(first_run())
    fake.sessions[a]["runner_online"] = False
    before = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            await until(lambda: a in app.state.engine.watcher.watching)
            [launch] = fake.calls("POST", f"/v1/hosts/{HOST_ID}/runners")
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            assert launch.json == {"session_id": a, "workspace": str(worktree.resolve())}

    asyncio.run(second_run())
    assert len(fake.calls("POST", "/v1/sessions")) == before and vault.read_card("CARD-01").generator_session_id == a


def test_a_restart_restarts_a_missing_specifier_or_planner_once(project, fake):
    async def first_run():
        async with running(project.parent, fake, session_start_attempts=1) as app:
            engine = app.state.engine
            second = await engine.create_plan(PROJECT, "Second", "Plan two.")
            await mcp(app, second.read_spec().session_id, "spec_submit", SPEC_BODY)
            fake.script("POST", "/v1/sessions", 500, {"error": {"code": "internal", "message": "boom"}})
            await engine.approve(PROJECT, 1, "SPEC")  # approved and committed, but no planner (its start keeps failing)
            await engine.create_plan(PROJECT, TITLE, DESCRIPTION)  # PLAN-002 without a specifier
            await asyncio.sleep(0.2)  # the background retries fail too
            assert second.read_plan() is None and app.state.registry.plan_vault(PROJECT, 2).read_spec().session_id is None
            return second

    second = asyncio.run(first_run())
    fake.overrides.clear()
    before = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            registry = app.state.registry
            await until(lambda: {"specifier_restarted", "planning_started"} <= set(kinds(app)))
            first = registry.plan_vault(PROJECT, 2)
            spec = first.read_spec()
            assert (spec.status, spec.title, spec.description) == ("under_development", TITLE, DESCRIPTION)
            worktree = registry.gits[PROJECT].plan_worktree(2)
            assert messages(fake, spec.session_id) == [specifier_message(registry.projects[PROJECT], first, worktree, TITLE, DESCRIPTION)]
            planner = second.read_plan().session_id
            assert messages(fake, planner) == [planner_message(registry.projects[PROJECT], second, registry.gits[PROJECT].plan_worktree(1))]
            await app.state.engine.start()
            await asyncio.sleep(0.2)

    asyncio.run(second_run())

    async def third_run():
        async with running(project.parent, fake) as app:
            await asyncio.sleep(0.2)
            assert kinds(app) == []

    asyncio.run(third_run())
    assert len(fake.calls("POST", "/v1/sessions")) - before == 2


def test_a_restart_while_the_next_evaluator_is_starting_never_applies_the_previous_verdict_again(project, fake, caplog):
    caplog.set_level(logging.INFO, logger="omnimaestro.engine")
    slow = {"session_start_attempts": 1000, "session_start_base_delay": 0.05, "session_start_max_delay": 0.05}
    unavailable = {"error": {"code": "unavailable", "message": "runner pool exhausted"}}

    async def first_run():
        async with running(project.parent, fake, **slow) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01", "First try.")
            first = await assigned(app, "CARD-01", "evaluator")
            await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: len(messages(fake, generator)) == 2)
            # The second evaluator cannot start: the app stops while its start is in backoff.
            fake.script("POST", "/v1/sessions", 503, unavailable)
            failed = len(fake.calls("POST", "/v1/sessions"))
            await generate(app, fake, vault, "CARD-01", "Second try.")
            await until(lambda: len(fake.calls("POST", "/v1/sessions")) > failed + 1)
            card = vault.read_card("CARD-01")
            assert (card.column, card.iteration, card.evaluator_session_ids) == ("reviewing", 1, [first])
            assert card.current_evaluator is None  # the review has no evaluator yet
            return vault, generator, first

    vault, generator, first = asyncio.run(first_run())
    sent = len(messages(fake, generator))

    async def second_run():
        async with running(project.parent, fake, **slow) as app:
            engine = app.state.engine
            # The previous evaluator ends a turn again (its verdict is still its last message): ignored.
            engine.watcher.watch(first)
            ignored = "turn end of evaluator " + first + " ignored"
            await until(lambda: any(session == first for session, _ in engine._inflight) or ignored in caplog.text)
            await asyncio.sleep(0.2)
            assert vault.read_card("CARD-01").iteration == 1
            before = len([r for r in fake.calls("POST", "/v1/sessions") if r.json["agent_id"] == app.state.omnigent.agent_ids[EVALUATOR]])
            fake.overrides.clear()
            second = await assigned(app, "CARD-01", "evaluator")
            await until(lambda: "turn end of evaluator " + first + " ignored" in caplog.text)

            card = vault.read_card("CARD-01")
            assert (card.column, card.iteration, card.evaluator_session_ids) == ("reviewing", 1, [first, second])
            assert [(e.iteration, e.kind, e.verdict) for e in card.log] == [(0, "generator", None), (0, "evaluator", "rejected"), (1, "generator", None)]
            assert len(messages(fake, generator)) == sent  # no second rejection
            assert len(session_creations(fake, app, EVALUATOR)) - before == 1
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await until(lambda: vault.read_card("CARD-01").column == "done")
            assert vault.read_card("CARD-01").iteration == 1

    asyncio.run(second_run())


def test_a_restart_before_the_rejection_reached_the_generator_delivers_it_and_ignores_the_stale_final_json(project, fake, caplog):
    caplog.set_level(logging.INFO, logger="omnimaestro.engine")

    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01", "First try.")
            await assigned(app, "CARD-01", "evaluator")
            await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: len(messages(fake, generator)) == 2)
            return vault, generator, messages(fake, generator)[-1]

    vault, generator, rejection = asyncio.run(first_run())
    # As if the app had stopped right after writing the card and before sending the rejection.
    vault.update_card("CARD-01", _set(pending_message=rejection))
    session = fake.sessions[generator]
    session["items"], session["status"] = session["items"][:-1], "idle"  # the stale final JSON is its latest message again
    sent, sessions = len(messages(fake, generator)), len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            await until(lambda: len(messages(fake, generator)) == sent + 1)
            assert messages(fake, generator)[-1] == rejection
            await until(lambda: vault.read_card("CARD-01").pending_message is None)
            await asyncio.sleep(0.3)
            card = vault.read_card("CARD-01")
            assert (card.column, card.iteration, card.generator_session_id) == ("executing", 1, generator)
            assert [e.kind for e in card.log] == ["generator", "evaluator"]  # the stale JSON was not applied
            await generate(app, fake, vault, "CARD-01", "Second try.")
            await assigned(app, "CARD-01", "evaluator")
            assert vault.read_card("CARD-01").column == "reviewing"

    asyncio.run(second_run())
    assert len(fake.calls("POST", "/v1/sessions")) == sessions + 1  # only the new evaluator
    assert "has a message its generator session never received; delivering it" in caplog.text


def test_a_restart_after_an_approved_verdict_and_before_the_merge_merges_without_a_second_verdict(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            return vault, await assigned(app, "CARD-01", "evaluator")

    vault, evaluator = asyncio.run(first_run())
    # As if the app had stopped right after recording the approved verdict and before merging.
    def approved(card):
        for criterion in card.criteria:
            criterion.result, criterion.evidence = "passed", "ok"
        card.log.append(LogEntry(card.iteration, "evaluator", "Verdict: approved.", "approved"))

    vault.update_card("CARD-01", approved)
    fake.reply(evaluator, json.dumps({"verdict": "approved", "criteria": [], "summary": "Verdict: approved."}))

    async def second_run():
        async with running(project.parent, fake) as app:
            await until(lambda: vault.read_card("CARD-01").column == "done")
            await assigned(app, "CARD-02")
            await asyncio.sleep(0.3)
            assert [(e.kind, e.verdict) for e in vault.read_card("CARD-01").log] == [("generator", None), ("evaluator", "approved")]

    asyncio.run(second_run())
    assert out(project, "log", "-1", "--format=%s", "omnimaestro/plan-001") == "PLAN-001: CARD-01 done"


def hang_first_messages(app, fake, agent: str) -> None:
    """Sends to `agent` sessions hang until the app stops: it stops between recording a session and its first message."""
    client, agent_id = app.state.engine.client, app.state.omnigent.agent_ids[agent]
    send = client.send_message

    async def hanging(session, text):
        if fake.sessions[session]["agent_id"] == agent_id:
            await asyncio.Event().wait()
        return await send(session, text)

    client.send_message = hanging


def test_a_restart_between_recording_the_generator_and_its_first_message_delivers_the_full_first_message_once(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            hang_first_messages(app, fake, GENERATOR)
            vault = await to_backlog(app, fake)
            await until(lambda: all(vault.read_card(card).generator_session_id for card in ("CARD-01", "CARD-03")))
            return vault, vault.read_card("CARD-01").generator_session_id

    vault, generator = asyncio.run(first_run())
    assert messages(fake, generator) == []
    sessions = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            assert await assigned(app, "CARD-01") == generator
            await asyncio.sleep(0.2)
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            assert list(map(unstamped, messages(fake, generator))) == [unstamped(generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree))]
            assert len(fake.calls("POST", "/v1/sessions")) == sessions  # the recorded session is kept
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
            assert vault.read_card("CARD-01").column == "reviewing"

    asyncio.run(second_run())


def test_a_restart_between_recording_the_evaluator_and_its_first_message_delivers_the_full_first_message_once(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            hang_first_messages(app, fake, EVALUATOR)
            await generate(app, fake, vault, "CARD-01")
            await until(lambda: vault.read_card("CARD-01").current_evaluator is not None)
            return vault, vault.read_card("CARD-01").current_evaluator

    vault, evaluator = asyncio.run(first_run())
    assert messages(fake, evaluator) == []
    sessions = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            assert await assigned(app, "CARD-01", "evaluator") == evaluator
            await asyncio.sleep(0.2)
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            assert messages(fake, evaluator) == [evaluator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree)]
            assert len(fake.calls("POST", "/v1/sessions")) == sessions
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await until(lambda: vault.read_card("CARD-01").column == "done")
            assert vault.read_card("CARD-01").evaluator_session_ids == [evaluator]

    asyncio.run(second_run())


async def all_done_without_remote(app, fake, remote) -> None:
    """Run the DAG Plan to Done with the remote unavailable when the last card finishes."""
    vault = await to_backlog(app, fake)
    await assigned(app, "CARD-01")
    await assigned(app, "CARD-03")
    await finish(app, fake, vault, "CARD-01")
    await finish(app, fake, vault, "CARD-03")
    await assigned(app, "CARD-02")
    remote.rename(remote.with_suffix(".off"))
    await finish(app, fake, vault, "CARD-02")
    await until(lambda: "plan_publish_failed" in kinds(app))


def assert_published_once(project, remote, prs) -> None:
    local = out(project, "rev-parse", "omnimaestro/plan-001")
    assert subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "omnimaestro/plan-001"], capture_output=True, text=True).stdout.strip() == local
    assert [pr["head"] for pr in prs.created] == ["omnimaestro/plan-001"]


def test_a_failed_plan_publish_is_retried_with_backoff(project, fake):
    remote, prs = project.parent.parent / "remote.git", FakePullRequests()

    async def scenario():
        async with running(project.parent, fake, prs=prs, session_start_base_delay=0.3, session_start_max_delay=0.3) as app:
            await all_done_without_remote(app, fake, remote)
            assert prs.created == []
            remote.with_suffix(".off").rename(remote)  # the remote is back before the next attempt
            await until(lambda: "plan_published" in kinds(app))
            assert [e.data["attempt"] for e in app.state.published if e.kind == "plan_publish_failed"] == [1]

    asyncio.run(scenario())
    assert_published_once(project, remote, prs)


def test_a_plan_whose_publish_failed_is_published_at_the_next_startup_once(project, fake):
    remote, prs = project.parent.parent / "remote.git", FakePullRequests()

    async def first_run():
        async with running(project.parent, fake, prs=prs) as app:
            await all_done_without_remote(app, fake, remote)

    asyncio.run(first_run())
    remote.with_suffix(".off").rename(remote)
    assert prs.created == []

    async def restart():
        async with running(project.parent, fake, prs=prs) as app:
            await until(lambda: "plan_published" in kinds(app))

    asyncio.run(restart())
    assert_published_once(project, remote, prs)

    async def third_run():
        async with running(project.parent, fake, prs=prs) as app:
            await asyncio.sleep(0.3)
            assert "plan_published" not in kinds(app) and "plan_publish_failed" not in kinds(app)

    asyncio.run(third_run())
    assert len(prs.created) == 1


def test_a_transient_omnigent_error_at_the_startup_check_keeps_the_card_watched_and_timed_until_it_reconciles(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            return vault, await assigned(app, "CARD-03")

    vault, generator = asyncio.run(first_run())
    fake.reply(generator, json.dumps({"status": "completed", "summary": "C built."}))  # a turn end missed while down
    fake.script("GET", f"/v1/sessions/{generator}", 500, {"error": {"code": "internal", "message": "transient"}})
    sessions = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            await until(lambda: generator in engine.watcher.watching and (PROJECT, 1, "CARD-03") in engine._timers)
            await asyncio.sleep(0.3)
            assert vault.read_card("CARD-03").column == "executing"
            fake.overrides.clear()
            await assigned(app, "CARD-03", "evaluator")
            card = vault.read_card("CARD-03")
            assert (card.column, card.generator_session_id) == ("reviewing", generator)

    asyncio.run(second_run())
    assert len(fake.calls("POST", "/v1/sessions")) == sessions + 1  # only the evaluator: the generator was not redispatched


@pytest.mark.parametrize("frees", ["spec_submit", "plan_submit", "reject"])
def test_a_slot_freed_by_another_plan_dispatches_the_backlog(project, fake, frees):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", tick_interval=0.1) as app:
            engine = app.state.engine
            first = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, first.read_spec().session_id, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            await mcp(app, first.read_plan().session_id, "plan_submit", DAG_PLAN)
            second = await engine.create_plan(PROJECT, "Second", "Plan two.")  # its specifier holds the only slot
            if frees == "plan_submit":
                await mcp(app, second.read_spec().session_id, "spec_submit", SPEC_BODY)
                await engine.approve(PROJECT, 2, "SPEC")  # now its planner holds it
            await engine.approve(PROJECT, 1, "PLAN")
            await asyncio.sleep(0.3)
            assert card_events(app, "card_dispatched") == [] and engine.active_sessions() == 1

            if frees == "spec_submit":
                await mcp(app, second.read_spec().session_id, "spec_submit", SPEC_BODY)
            elif frees == "plan_submit":
                await mcp(app, second.read_plan().session_id, "plan_submit", DAG_PLAN)
            else:
                await engine.reject(PROJECT, 2)
            await assigned(app, "CARD-01")
            assert card_events(app, "card_dispatched") == ["CARD-01"] and first.read_card("CARD-01").column == "executing"

    asyncio.run(scenario())


def test_a_transient_omnigent_error_when_reading_a_turn_end_does_not_lose_the_final_json(project, fake, caplog):
    caplog.set_level(logging.WARNING, logger="omnimaestro.engine")

    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            engine, loop = app.state.engine, asyncio.get_running_loop()
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            get_session, failing_until = engine.client.get_session, [0.0]

            async def flaky(session_id, *, include_items=True):
                if session_id == generator and include_items and loop.time() < failing_until[0]:
                    raise OmnigentError(f"Omnigent GET /v1/sessions/{session_id} failed: transient")
                return await get_session(session_id, include_items=include_items)

            engine.client.get_session = flaky
            failing_until[0] = loop.time() + 0.4  # every read of the turn end fails for a moment
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")  # well before any stage timeout
            assert vault.read_card("CARD-01").column == "reviewing"
            assert "transient" in caplog.text

    asyncio.run(scenario())


def crash_on(app, transition: str) -> None:
    """The app "crashes" at the first side effect of a Done/blocked `transition`: its email or its vault commit."""
    git = app.state.registry.gits[PROJECT]
    commit = git.commit_vault

    def crash(*args, **kwargs):
        raise asyncio.CancelledError

    def commit_or_crash(plan, name, card_id=None):
        return crash() if name == transition else commit(plan, name, card_id)

    setattr(app.state.notifier, transition, crash)
    git.commit_vault = commit_or_crash


def commits(project) -> list[str]:
    return out(project, "log", "--format=%s", "omnimaestro/plan-001").splitlines()


def test_a_crash_between_the_blocked_write_and_its_effects_is_completed_at_restart_once(project, fake, smtp_sink):
    async def first_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink), executing_timeout=0.3) as app:
            crash_on(app, "card_blocked")
            vault = await to_backlog(app, fake)
            await until(lambda: all(vault.read_card(card).attention == "blocked" for card in ("CARD-01", "CARD-03")))
            await asyncio.sleep(0.2)
            return vault

    vault = asyncio.run(first_run())
    assert card_emails(smtp_sink) == [] and not [c for c in commits(project) if c.endswith("blocked")]

    blocked = [f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A", f"[Omnimaestro] {PROJECT} PLAN-001 CARD-03 blocked: C"]

    async def restart():
        async with running(project.parent, fake, *smtp_args(smtp_sink)):
            await until(lambda: sorted(card_emails(smtp_sink)) == blocked)
            await until(lambda: sorted(c for c in commits(project) if c.endswith("blocked")) == ["PLAN-001: CARD-01 blocked", "PLAN-001: CARD-03 blocked"])

    asyncio.run(restart())

    async def third_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)):
            await asyncio.sleep(0.3)

    asyncio.run(third_run())
    assert sorted(card_emails(smtp_sink)) == blocked
    assert len([c for c in commits(project) if c.endswith("blocked")]) == 2
    assert vault.read_card("CARD-01").pending_effect is None


def test_a_crash_between_the_done_write_and_its_effects_is_completed_at_restart_once(project, fake, smtp_sink):
    async def first_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            crash_on(app, "card_done")
            await finish(app, fake, vault, "CARD-01")
            await asyncio.sleep(0.2)
            return vault

    vault = asyncio.run(first_run())
    assert card_emails(smtp_sink) == [] and "PLAN-001: CARD-01 done" not in commits(project)

    async def restart():
        async with running(project.parent, fake, *smtp_args(smtp_sink)):
            await until(lambda: card_emails(smtp_sink) == [f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 done: A"])
            await until(lambda: "PLAN-001: CARD-01 done" in commits(project))
            # Its dependency is Done (B may already have started before the crash: the owed effects never hold the dispatch).
            await until(lambda: vault.read_card("CARD-02").column == "executing" and vault.read_card("CARD-02").generator_session_id)

    asyncio.run(restart())

    async def third_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)):
            await asyncio.sleep(0.3)

    asyncio.run(third_run())
    assert card_emails(smtp_sink) == [f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 done: A"]
    assert commits(project).count("PLAN-001: CARD-01 done") == 1 and vault.read_card("CARD-01").pending_effect is None


def fail_next_send(app, fake, agent: str) -> None:
    """The next message sent to an `agent` session fails once with a 503 (nothing reaches Omnigent)."""
    client, agent_id = app.state.engine.client, app.state.omnigent.agent_ids[agent]
    send, armed = client.send_message, [True]

    async def flaky(session, text):
        if armed[0] and fake.sessions[session]["agent_id"] == agent_id:
            armed[0] = False
            raise OmnigentAPIError("POST", f"/v1/sessions/{session}/events", 503, {"error": {"code": "unavailable", "message": "busy"}})
        return await send(session, text)

    client.send_message = flaky


def test_a_transient_error_sending_the_first_message_is_retried_without_blocking(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            fail_next_send(app, fake, GENERATOR)
            vault = await to_backlog(app, fake)
            a, c = await assigned(app, "CARD-01"), await assigned(app, "CARD-03")
            git, target = app.state.registry.gits[PROJECT], app.state.registry.projects[PROJECT]
            for card, session in (("CARD-01", a), ("CARD-03", c)):
                assert list(map(unstamped, messages(fake, session))) == [unstamped(generator_message(target, vault, card, git.card_worktree(1, card)))]
            assert "card_blocked" not in kinds(app) and all(vault.read_card(card).attention == "none" for card in ("CARD-01", "CARD-03"))
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")

    asyncio.run(scenario())


def test_a_transient_error_sending_the_rejection_is_retried_without_blocking(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
            fail_next_send(app, fake, GENERATOR)
            await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: vault.read_card("CARD-01").pending_message is None and vault.read_card("CARD-01").column == "executing")
            card = vault.read_card("CARD-01")
            assert (card.attention, card.iteration) == ("none", 1) and "card_blocked" not in kinds(app)
            assert len(messages(fake, generator)) == 2 and messages(fake, generator)[-1].startswith("# Omnimaestro: CARD-01 rejected")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator", 2)

    asyncio.run(scenario())


def test_the_tick_delivers_an_owed_message_once_omnigent_recovers_from_a_long_outage(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
            await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: len(messages(fake, generator)) == 2)
            return vault, generator, messages(fake, generator)[-1]

    vault, generator, rejection = asyncio.run(first_run())
    vault.update_card("CARD-01", _set(pending_message=rejection))  # stopped before the rejection was sent
    session = fake.sessions[generator]
    session["items"], session["status"] = session["items"][:-1], "idle"
    fake.script("GET", f"/v1/sessions/{generator}", 503, {"error": {"code": "unavailable", "message": "down"}})
    sent = len(messages(fake, generator))

    async def second_run():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            await asyncio.sleep(0.6)  # longer than the startup re-checks
            assert len(messages(fake, generator)) == sent
            fake.overrides.clear()
            await until(lambda: vault.read_card("CARD-01").pending_message is None)
            assert messages(fake, generator)[sent:] == [rejection]
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")

    asyncio.run(second_run())


def test_the_tick_redispatches_a_card_whose_session_is_gone_after_an_outage_once(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            await to_backlog(app, fake)
            await assigned(app, "CARD-03")
            return await assigned(app, "CARD-01")

    generator = asyncio.run(first_run())
    del fake.sessions[generator]  # Omnigent comes back without it
    fake.script("GET", f"/v1/sessions/{generator}", 503, {"error": {"code": "unavailable", "message": "down"}})

    async def second_run():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            await asyncio.sleep(0.6)
            assert assignments(app, "CARD-01") == []
            fake.overrides.clear()
            new = await assigned(app, "CARD-01")
            await asyncio.sleep(0.4)
            assert new != generator and assignments(app, "CARD-01") == [new]

    asyncio.run(second_run())


def test_the_tick_redispatches_a_card_whose_session_was_deleted_at_runtime_once(project, fake):
    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            del fake.sessions[generator]
            new = await assigned(app, "CARD-01", n=2)
            await asyncio.sleep(0.4)
            assert new != generator and assignments(app, "CARD-01") == [generator, new]
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            assert list(map(unstamped, messages(fake, new))) == [unstamped(generator_message(app.state.registry.projects[PROJECT], vault, "CARD-01", worktree))]

    asyncio.run(scenario())


def test_the_tick_publishes_a_plan_whose_publish_retries_were_exhausted(project, fake):
    remote, prs = project.parent.parent / "remote.git", FakePullRequests()

    async def scenario():
        async with running(project.parent, fake, prs=prs, tick_interval=0.5) as app:
            await all_done_without_remote(app, fake, remote)
            await until(lambda: 5 in [e.data["attempt"] for e in app.state.published if e.kind == "plan_publish_failed"])
            remote.with_suffix(".off").rename(remote)
            await until(lambda: "plan_published" in kinds(app))

    asyncio.run(scenario())
    assert_published_once(project, remote, prs)


# --- Failure-mode analysis: specifier/planner, Regenerate, runner relaunch, owed effects ----------


def test_a_transient_error_sending_the_specifier_first_message_is_retried(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            fail_next_send(app, fake, SPECIFIER)
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)  # returns: the retries run in the background
            specifier = vault.read_spec().session_id
            await until(lambda: messages(fake, specifier))
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            assert messages(fake, specifier) == [specifier_message(app.state.registry.projects[PROJECT], vault, worktree, TITLE, DESCRIPTION)]

    asyncio.run(scenario())


def test_a_restart_briefs_a_specifier_recorded_before_its_first_message_once(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            hang_first_messages(app, fake, SPECIFIER)
            creating = asyncio.create_task(app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION))
            await until(lambda: app.state.registry.index.plans() and app.state.registry.index.plans()[0]["spec_session_id"])
            creating.cancel()
            return app.state.registry.index.plans()[0]["spec_session_id"]

    specifier = asyncio.run(first_run())
    assert messages(fake, specifier) == []
    sessions = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake) as app:
            await until(lambda: len(messages(fake, specifier)) == 1)
            await asyncio.sleep(0.2)
            vault, worktree = app.state.registry.plan_vault(PROJECT, 1), app.state.registry.gits[PROJECT].plan_worktree(1)
            assert messages(fake, specifier) == [specifier_message(app.state.registry.projects[PROJECT], vault, worktree, TITLE, DESCRIPTION)]

    asyncio.run(second_run())
    assert len(fake.calls("POST", "/v1/sessions")) == sessions


def test_a_restart_replaces_a_planner_session_that_is_gone(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            await app.state.engine.approve(PROJECT, 1, "SPEC")
            return vault, vault.read_plan().session_id

    vault, planner = asyncio.run(first_run())
    del fake.sessions[planner]

    async def second_run():
        async with running(project.parent, fake) as app:
            await until(lambda: "planning_started" in kinds(app))
            new = vault.read_plan().session_id
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            assert new != planner and fake.sessions[new]["agent_id"] == app.state.omnigent.agent_ids[PLANNER]
            assert messages(fake, new) == [planner_message(app.state.registry.projects[PROJECT], vault, worktree)]

    asyncio.run(second_run())


def test_regenerate_whose_instructions_cannot_be_delivered_keeps_them_owed_until_delivered(project, fake):
    async def scenario():
        async with running(project.parent, fake, session_start_attempts=2, tick_interval=0.1) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = vault.read_spec().session_id
            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            fake.script("POST", f"/v1/sessions/{specifier}/events", 503, {"error": {"code": "unavailable", "message": "down"}})
            await engine.regenerate(PROJECT, 1, "SPEC", "Add retries.")  # the user is not held through the backoff
            spec = vault.read_spec()
            assert (spec.status, spec.pending_message) == ("under_development", "Add retries.")  # never lost
            await asyncio.sleep(0.3)
            fake.overrides.clear()
            await until(lambda: vault.read_spec().pending_message is None)  # delivered by the background job or the tick
            assert messages(fake, specifier)[-1] == "Add retries."  # the 503 attempts are recorded by the fake too

    asyncio.run(scenario())


def test_a_transient_error_while_relaunching_an_offline_runner_does_not_redispatch(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            await to_backlog(app, fake)
            await assigned(app, "CARD-03")
            return await assigned(app, "CARD-01")

    generator = asyncio.run(first_run())
    fake.sessions[generator]["runner_online"] = False
    fake.script("POST", f"/v1/hosts/{HOST_ID}/runners", 200, {"runner_id": "runner_fixed", "status": "launching"})
    fake.script("GET", "/v1/runners/runner_fixed/status", 503, {"error": {"code": "unavailable", "message": "busy"}})
    sessions = len(fake.calls("POST", "/v1/sessions"))

    async def second_run():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            await asyncio.sleep(0.3)
            fake.overrides.pop(("GET", "/v1/runners/runner_fixed/status"))
            await until(lambda: len(fake.calls("GET", "/v1/runners/runner_fixed/status")) > 0 and generator in app.state.engine.watcher.watching)
            await asyncio.sleep(0.3)
            assert assignments(app, "CARD-01") == []

    asyncio.run(second_run())
    assert len(fake.calls("POST", "/v1/sessions")) == sessions


def test_owed_effects_whose_commit_failed_are_delivered_by_the_tick(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink), executing_timeout=0.3, tick_interval=0.1) as app:
            git = app.state.registry.gits[PROJECT]
            commit, failures = git.commit_vault, []

            def flaky(plan, name, card_id=None):
                if name == "card_blocked" and not failures:
                    failures.append(card_id)
                    raise GitError("git commit failed: index.lock exists")
                return commit(plan, name, card_id)

            git.commit_vault = flaky
            vault = await to_backlog(app, fake)
            await until(lambda: all(vault.read_card(card).attention == "blocked" for card in ("CARD-01", "CARD-03")))
            await until(lambda: sorted(c for c in commits(project) if c.endswith("blocked")) == ["PLAN-001: CARD-01 blocked", "PLAN-001: CARD-03 blocked"])
            await until(lambda: all(vault.read_card(card).pending_effect is None for card in ("CARD-01", "CARD-03")))
            assert len(failures) == 1

    asyncio.run(scenario())
