"""Engine failure modes (FMEA): one regression test per defect, against the fake Omnigent only."""

import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import omnimaestro.engine as engine_module
import omnimaestro.vault as vault_module
from fake_omnigent import HOST_ID, sse
from omnimaestro.engine import _set
from omnimaestro.omnigent import OmnigentError
from test_engine import (  # noqa: F401 (fixtures)
    APPROVAL, DESCRIPTION, PROJECT, QUESTION, SPEC_BODY, TITLE, assigned, assignments, fake, kinds, mcp, messages, out, project, running, smtp_args,
    tool, until,
)
from test_engine_cards import DAG_PLAN, card_emails, commit_in, commits, evaluate, finish, generate, to_backlog

REPROMPT = "# Omnimaestro: final answer missing"


def gitdir(worktree: Path) -> Path:
    return Path(out(worktree, "rev-parse", "--absolute-git-dir"))


def answer_all(question: dict) -> dict:
    return {q["question"]: [q["options"][0]["label"]] if q["multiSelect"] else q["options"][0]["label"] for q in question["params"]["ask_user_question"]["questions"]}


# --- N1: questions never override `attention: blocked` -------------------------------------------


def test_a_question_never_unblocks_a_blocked_card_nor_does_a_late_final_json(project, fake):
    async def scenario():
        async with running(project.parent, fake, executing_timeout=0.3) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await until(lambda: any(r.json.get("type") == "interrupt" for r in fake.calls("POST", f"/v1/sessions/{generator}/events")))
            await asyncio.sleep(0.1)  # the block is complete (the session was unwatched)
            engine.watcher.watch(generator)  # its session still talks
            fake.sessions[generator]["pending_elicitations"] = [QUESTION]
            await until(lambda: vault.read_card("CARD-01").question is not None)
            assert vault.read_card("CARD-01").attention == "blocked"
            await engine.answer(PROJECT, 1, "CARD-01", answer_all(QUESTION))
            fake.sessions[generator]["pending_elicitations"] = []
            fake.reply(generator, json.dumps({"status": "completed", "summary": "done late"}))
            await asyncio.sleep(0.4)
            card = vault.read_card("CARD-01")
            assert (card.column, card.attention, card.question) == ("executing", "blocked", None)

    asyncio.run(scenario())


# --- N2/N27: specifier and planner sessions recover like the cards -------------------------------


def test_a_specifier_whose_first_message_failed_is_briefed_in_the_background(project, fake):
    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1, session_start_attempts=2) as app:
            engine = app.state.engine
            send = engine.client.send_message

            async def refused(session, text):
                raise OmnigentError("connection refused (simulated)")

            engine.client.send_message = refused
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)  # the user is not held through the backoff
            specifier = vault.read_spec().session_id
            assert specifier and messages(fake, specifier) == []
            await asyncio.sleep(0.3)
            engine.client.send_message = send
            await until(lambda: len(messages(fake, specifier)) == 1)
            assert messages(fake, specifier)[0].startswith("# Omnimaestro SPECIFIER assignment")

    asyncio.run(scenario())


def test_a_plan_whose_specifier_could_not_start_gets_one_from_the_tick(project, fake):
    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1, session_start_attempts=2) as app:
            fake.script("POST", "/v1/sessions", 503, {"error": {"code": "unavailable", "message": "down"}})
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            assert vault.read_spec().session_id is None
            await asyncio.sleep(0.3)
            fake.overrides.clear()
            await until(lambda: vault.read_spec().session_id is not None)
            await until(lambda: len(messages(fake, vault.read_spec().session_id)) == 1)

    asyncio.run(scenario())


def test_the_planner_is_reprompted_when_its_turn_ends_without_plan_submit(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            planner = vault.read_plan().session_id
            for n in (2, 3):
                fake.reply(planner, "I wrote the PLAN.")  # but never called plan_submit
                await until(lambda: len(messages(fake, planner)) == n)
                assert messages(fake, planner)[-1].startswith(REPROMPT)
            fake.reply(planner, "Done.")
            await until(lambda: "document_stalled" in kinds(app))
            assert len(messages(fake, planner)) == 3  # bounded

    asyncio.run(scenario())


# --- N4: a missing/invalid final JSON is re-prompted, then blocked with the reason ----------------


def test_a_turn_without_final_json_is_reprompted_then_blocked_with_the_reason(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            for n in (2, 3):
                fake.reply(generator, "API Error: 529 Overloaded")
                await until(lambda: len(messages(fake, generator)) == n)
                assert messages(fake, generator)[-1].startswith(REPROMPT) and "no JSON object" in messages(fake, generator)[-1]
            fake.reply(generator, json.dumps({"status": "failed", "summary": "gave up"}))
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == 'The generator ended 3 turns without the required final JSON: `status` must be "completed".'

            # After a re-prompt, a valid final JSON moves the card on as usual.
            generator = await assigned(app, "CARD-03")
            fake.reply(generator, "Working on it.")
            await until(lambda: len(messages(fake, generator)) == 2)
            await generate(app, fake, vault, "CARD-03")
            await assigned(app, "CARD-03", "evaluator")

    asyncio.run(scenario())


# --- N8: a user chat in the middle of a turn does not hide the final JSON ------------------------


def test_a_user_chat_during_the_turn_does_not_hide_the_final_json(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            session = fake.sessions[generator]
            await engine.chat(PROJECT, 1, "CARD-01", "FYI: also keep the logs tidy")  # queued during the turn
            chat = session["items"].pop()

            def message(role, text):
                kind = "output_text" if role == "assistant" else "input_text"
                return {"id": "item_" + uuid.uuid4().hex, "type": "message", "role": role, "content": [{"type": kind, "text": text}]}

            session["items"] += [message("assistant", json.dumps({"status": "completed", "summary": "Built it."})), chat]
            fake.reply(generator, "Sure, noted.")  # the queued chat is answered after the final JSON
            await assigned(app, "CARD-01", "evaluator")
            assert vault.read_card("CARD-01").log[-1].text == "Built it."

    asyncio.run(scenario())


# --- N5/N21: a failing approval commit never undoes the approval; staged leftovers never block a merge ---


def test_a_failing_approval_commit_is_owed_and_planning_starts_anyway(project, fake):
    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1, session_start_attempts=2) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            flag = failing_commits(app, "spec_approved")  # e.g. a stale index.lock
            await engine.approve(PROJECT, 1, "SPEC")
            assert "planning_started" in kinds(app) and vault.read_plan().session_id
            assert vault.read_spec().status == "approved" and "PLAN-001: SPEC approved" not in commits(project)  # the commit is owed
            flag.clear()
            await until(lambda: "PLAN-001: SPEC approved" in commits(project))  # the tick delivers the owed commit
            await until(lambda: vault.read_spec().pending_effect is None)

    asyncio.run(scenario())


def test_the_project_s_failing_hooks_never_stop_the_engine_s_commits_and_merges(project, fake):
    hooks = project / ".git" / "hooks"
    parked = project / ".git" / "hooks-parked"

    def install():
        hooks.mkdir(exist_ok=True)
        for name in ("pre-commit", "pre-merge-commit"):
            (hooks / name).write_text(f"#!/bin/sh\necho '{name}....Failed' >&2\nexit 1\n")
            os.chmod(hooks / name, 0o755)

    async def scenario():
        async with running(project.parent, fake, session_start_attempts=2) as app:
            engine = app.state.engine
            install()
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            assert "PLAN-001: SPEC approved" in commits(project) and vault.read_spec().pending_effect is None
            await mcp(app, vault.read_plan().session_id, "plan_submit", DAG_PLAN)
            await engine.approve(PROJECT, 1, "PLAN")
            assert "PLAN-001: PLAN approved" in commits(project) and vault.read_plan().pending_effect is None
            await assigned(app, "CARD-01")
            hooks.rename(parked)  # the agent's own commit (it still runs the Project's hooks; here they pass)
            commit_in(app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01"), "a.txt", "A\n", "A")
            parked.rename(hooks)
            await finish(app, fake, vault, "CARD-01")  # the merge commit and the vault commits, with the hooks failing
            await until(lambda: "PLAN-001: CARD-01 done" in commits(project))
            card = vault.read_card("CARD-01")
            assert (card.column, card.attention, card.pending_effect) == ("done", "none", None)
            assert {"PLAN-001: merge CARD-01", "PLAN-001: CARD-01 merged"} <= set(commits(project))
            assert (app.state.registry.gits[PROJECT].plan_worktree(1) / "a.txt").read_text() == "A\n"

    asyncio.run(scenario())


def test_a_merge_with_staged_vault_leftovers_succeeds(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            commit_in(app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01"), "a.txt", "A\n", "A")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            out(worktree, "add", "--", ".omnimaestro")  # e.g. a crash between `git add` and `git commit`
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await until(lambda: vault.read_card("CARD-01").column == "done")
            assert vault.read_card("CARD-01").attention == "none"

    asyncio.run(scenario())


# --- N6: transient git errors are retried; startup never fails on one card ------------------------


def test_a_transient_git_lock_on_merge_is_retried_without_blocking(project, fake):
    async def scenario():
        async with running(project.parent, fake, session_start_attempts=20, session_start_base_delay=0.05, session_start_max_delay=0.05) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
            lock = gitdir(app.state.registry.gits[PROJECT].plan_worktree(1)) / "index.lock"
            lock.write_text("")  # e.g. the user's git holds the Plan worktree index
            await evaluate(app, fake, vault, "CARD-01", "approved")
            await asyncio.sleep(0.3)
            lock.unlink()
            await until(lambda: vault.read_card("CARD-01").column == "done")
            assert vault.read_card("CARD-01").attention == "none"

    asyncio.run(scenario())


def test_startup_survives_owed_effects_it_cannot_deliver_yet(project, fake, smtp_sink):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await assigned(app, "CARD-03")
            return vault

    vault = asyncio.run(first_run())
    # Hand edits / crash leftovers: a blocked card with an owed effect and no Blocked log entry, and a stale index.lock.
    vault.update_card("CARD-01", _set(attention="blocked", pending_effect="card_blocked@x", pending_email="card_blocked@y"))
    lock = gitdir(vault.path) / "index.lock"
    lock.write_text("")

    async def restart():
        async with running(project.parent, fake, *smtp_args(smtp_sink), tick_interval=0.1, session_start_attempts=2) as app:
            await until(lambda: card_emails(smtp_sink) == [f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A"])
            await asyncio.sleep(0.3)  # several ticks: the commit is retried, the email is not sent again
            assert "PLAN-001: CARD-01 blocked" not in commits(project) and len(card_emails(smtp_sink)) == 1
            lock.unlink()
            await until(lambda: "PLAN-001: CARD-01 blocked" in commits(project))
            await until(lambda: vault.read_card("CARD-01").pending_effect is None)
            assert len(card_emails(smtp_sink)) == 1
            assert "card_assigned" not in kinds(app) or assignments(app, "CARD-03") == []  # the other card is untouched

    asyncio.run(restart())


# --- N7: stale questions never disable the stage timeout -----------------------------------------


def test_a_question_whose_session_is_gone_is_cleared_and_the_card_redispatched(project, fake):
    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            fake.sessions[generator]["pending_elicitations"] = [QUESTION]
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            del fake.sessions[generator]  # deleted in Omnigent
            new = await assigned(app, "CARD-01", n=2)
            card = vault.read_card("CARD-01")
            assert (card.attention, card.question, card.generator_session_id) == ("none", None, new)
            assert "question_resolved" in kinds(app)

    asyncio.run(scenario())


def test_a_question_resolved_while_down_is_cleared_at_restart(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            fake.sessions[generator]["pending_elicitations"] = [QUESTION]
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            return vault, generator

    vault, generator = asyncio.run(first_run())
    fake.sessions[generator]["pending_elicitations"] = []  # answered in the Omnigent UI (or expired) while down
    fake.sessions[generator]["status"] = "running"

    async def restart():
        async with running(project.parent, fake, executing_timeout=0.4):
            await until(lambda: vault.read_card("CARD-01").question is None)
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")  # the stage timeout works again
            assert vault.read_card("CARD-01").log[-1].text == "Executing exceeded its timeout of 0.4 seconds."

    asyncio.run(restart())


# --- N9: any unexpected error in a transition blocks the card with its reason --------------------


def test_an_unexpected_error_in_a_transition_blocks_the_card_with_its_reason(project, fake, monkeypatch):
    def broken(*args):
        raise RuntimeError("context assembly exploded")

    async def scenario():
        async with running(project.parent, fake) as app:
            monkeypatch.setattr(engine_module, "generator_message", broken)
            vault = await to_backlog(app, fake)
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            assert vault.read_card("CARD-01").log[-1].text == "RuntimeError: context assembly exploded"

    asyncio.run(scenario())


def test_retry_recreates_a_card_worktree_that_was_deleted(project, fake):
    async def scenario():
        async with running(project.parent, fake, executing_timeout=0.3) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            del fake.sessions[generator]
            shutil.rmtree(app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01"))  # still registered in git
            engine.config = engine.config.__class__(**{**engine.config.__dict__, "executing_timeout": 3600.0})
            await engine.retry(PROJECT, 1, "CARD-01")
            new = await assigned(app, "CARD-01", n=2)
            assert vault.read_card("CARD-01").attention == "none" and fake.sessions[new]["workspace"]
            assert (app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01") / "code.txt").is_file()

    asyncio.run(scenario())


# --- N10/N30: one corrupt file breaks neither the other cards, the tick nor the startup -----------


def test_a_corrupt_card_file_neither_breaks_the_other_cards_nor_the_startup(project, fake):
    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            path = vault.card_path("CARD-02")
            path.write_text(path.read_text().replace("## References", "## Refs"))  # hand edit
            await generate(app, fake, vault, "CARD-01")
            await assigned(app, "CARD-01", "evaluator")
            row = next(r for r in app.state.index.cards() if r["id"] == "CARD-01")
            assert (vault.read_card("CARD-01").column, row["column"]) == ("reviewing", "reviewing")
            assert str(path) in app.state.index.errors
        async with running(project.parent, fake) as app:
            assert str(path) in app.state.index.errors and {r["id"] for r in app.state.index.cards()} == {"CARD-01", "CARD-03"}

    asyncio.run(scenario())


# --- N11: the card files are validated at plan_submit ----------------------------------------------


def test_a_plan_with_mixed_code_fences_decomposes_into_readable_cards(project, fake):
    plan = DAG_PLAN.replace("Depends on:\n\n#### Tasks\n- [ ] Build A", "Depends on:\n\nExample:\n\n```text\n~~~\n```\n\n#### Tasks\n- [ ] Build A", 1)

    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            result = await mcp(app, vault.read_plan().session_id, "plan_submit", plan)
            # With the shared fence scanner, the card renders and reads back: the PLAN is accepted and decomposed.
            assert result["isError"] is False
            await engine.approve(PROJECT, 1, "PLAN")
            assert [c.id for c in vault.list_cards()] == ["CARD-01", "CARD-02", "CARD-03"]
            assert "```text\n~~~\n```" in vault.read_card("CARD-01").description

    asyncio.run(scenario())


# --- N12: PLAN approval and the card files ---------------------------------------------------------


def test_a_plan_approved_without_its_cards_gets_them_at_restart(project, fake, monkeypatch):
    real, calls = vault_module._atomic_write, [0]

    def flaky(path, text):
        if path.parent.name.endswith("-cards-") or "-cards-" in path.parent.name:
            calls[0] += 1
            if calls[0] == 2:
                raise OSError(28, "No space left on device (simulated)")
        real(path, text)

    async def first_run():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            await mcp(app, vault.read_plan().session_id, "plan_submit", DAG_PLAN)
            monkeypatch.setattr(vault_module, "_atomic_write", flaky)
            await engine.approve(PROJECT, 1, "PLAN")  # all cards or none
            monkeypatch.setattr(vault_module, "_atomic_write", real)
            assert vault.read_plan().status == "approved" and vault.list_cards() == []
            return vault

    vault = asyncio.run(first_run())

    async def restart():
        async with running(project.parent, fake) as app:
            await until(lambda: [c.id for c in vault.list_cards()] == ["CARD-01", "CARD-02", "CARD-03"])
            await assigned(app, "CARD-01")

    asyncio.run(restart())


# --- N14: a blocked card's turn is interrupted; Retry watches it again ---------------------------


def test_a_blocked_card_has_its_turn_interrupted_and_is_watched_again_on_retry(project, fake):
    async def scenario():
        async with running(project.parent, fake, executing_timeout=0.3) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await until(lambda: any(r.json.get("type") == "interrupt" for r in fake.calls("POST", f"/v1/sessions/{generator}/events")))
            assert generator not in engine.watcher.watching and fake.sessions[generator]["status"] == "idle"
            engine.config = engine.config.__class__(**{**engine.config.__dict__, "executing_timeout": 3600.0})
            await engine.retry(PROJECT, 1, "CARD-01")
            await until(lambda: generator in engine.watcher.watching and vault.read_card("CARD-01").pending_message is None)

    asyncio.run(scenario())


# --- N15: a replaced session is archived -----------------------------------------------------------


def test_a_session_replaced_after_a_definitive_relaunch_failure_is_archived(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-03")
            return vault, await assigned(app, "CARD-01")

    vault, old = asyncio.run(first_run())
    fake.sessions[old]["runner_online"] = False
    fake.script("POST", f"/v1/hosts/{HOST_ID}/runners", 409, {"error": {"code": "conflict", "message": "workspace gone"}})

    async def restart():
        async with running(project.parent, fake) as app:
            new = await assigned(app, "CARD-01")
            assert new != old and fake.sessions[old]["archived"] is True and old not in app.state.engine.watcher.watching

    asyncio.run(restart())


# --- N16/N20/N24: Reject is serialized with in-flight jobs, finished after a stop, and prunes state --


def test_a_reject_during_a_session_start_archives_the_new_session(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            await mcp(app, vault.read_plan().session_id, "plan_submit", DAG_PLAN)
            create = engine.client.create_session

            async def slow(**kwargs):
                session = await create(**kwargs)
                await asyncio.sleep(0.3)  # response latency
                return session

            engine.client.create_session = slow
            await engine.approve(PROJECT, 1, "PLAN")  # CARD-01/03 sessions are being created
            await asyncio.sleep(0.05)
            await engine.reject(PROJECT, 1)
            await asyncio.sleep(0.8)
            assert [s["title"] for s in fake.sessions.values() if not s["archived"]] == []
            assert engine.watcher.watching == set() and engine._timers == {}
            assert not [key for key in engine._locks if key[:2] == (PROJECT, 1) and not engine._locks[key].locked()]

    asyncio.run(scenario())


def test_an_interrupted_reject_is_finished_at_startup(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await assigned(app, "CARD-03")
            return vault

    vault = asyncio.run(first_run())
    (vault.path / "REJECTING").write_text("")  # stopped right after the Reject started

    async def restart():
        async with running(project.parent, fake) as app:
            await until(lambda: "plan_rejected" in kinds(app))
            assert app.state.index.plans() == [] and not vault.path.exists()
            assert all(s["archived"] for s in fake.sessions.values() if s.get("title", "").startswith(PROJECT))
            assert "card_assigned" not in kinds(app)

    asyncio.run(restart())


# --- N17: Approve/Regenerate never act on a document the user has not seen ----------------------


def test_approve_refuses_a_document_changed_since_it_was_opened(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            seen = vault.read_spec().updated_at
            try:
                await engine.approve(PROJECT, 1, "SPEC", expected_updated_at="2000-01-01T00:00:00+00:00")
                raise AssertionError("approved a document the user did not see")
            except engine_module.EngineError as error:
                assert "changed since it was opened" in str(error)
            assert vault.read_spec().status == "under_review"
            await engine.approve(PROJECT, 1, "SPEC", expected_updated_at=seen)
            assert vault.read_spec().status == "approved"

    asyncio.run(scenario())


# --- N18: startup does not hold the lifespan ------------------------------------------------------


def test_startup_reconciliation_runs_in_the_background(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            await to_backlog(app, fake)
            await assigned(app, "CARD-03")
            return await assigned(app, "CARD-01")

    generator = asyncio.run(first_run())
    fake.sessions[generator]["runner_online"] = False
    fake.script("POST", f"/v1/hosts/{HOST_ID}/runners", 200, {"runner_id": "runner_slow", "status": "launching"})
    fake.script("GET", "/v1/runners/runner_slow/status", 200, {"runner_id": "runner_slow", "online": False})  # never comes up

    async def restart():
        started = time.monotonic()
        async with running(project.parent, fake):
            assert time.monotonic() - started < 5  # not the 30 s runner wait

    asyncio.run(restart())


# --- N19: several pending questions per session ---------------------------------------------------


def test_two_pending_questions_of_a_session_are_both_kept_and_answered_in_turn(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            fake.sessions[generator]["pending_elicitations"] = [QUESTION, APPROVAL]
            await until(lambda: len(vault.read_card("CARD-01").queued_questions) == 1)
            card = vault.read_card("CARD-01")
            assert (card.question["elicitation_id"], card.queued_questions[0]["elicitation_id"]) == (QUESTION["elicitation_id"], APPROVAL["elicitation_id"])
            await engine.answer(PROJECT, 1, "CARD-01", action="accept", elicitation_id=APPROVAL["elicitation_id"])
            assert vault.read_card("CARD-01").queued_questions == [] and vault.read_card("CARD-01").attention == "question"
            await engine.answer(PROJECT, 1, "CARD-01", answer_all(QUESTION))
            assert (vault.read_card("CARD-01").attention, vault.read_card("CARD-01").question) == ("none", None)

    asyncio.run(scenario())


# --- N22/N23: malformed inputs never abort a transition -------------------------------------------


def test_a_malformed_question_is_recorded_and_published_even_if_its_email_cannot_be_rendered(project, fake, smtp_sink, caplog):
    caplog.set_level(logging.ERROR, logger="omnimaestro.notifications")
    bad = {"elicitation_id": "elicit_claude_bad", "params": {"message": "?", "ask_user_question": {"questions": ["not a dict"]}}}

    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            fake.sessions[generator]["pending_elicitations"] = [bad]
            await until(lambda: "question_asked" in kinds(app))
            assert vault.read_card("CARD-01").question["elicitation_id"] == "elicit_claude_bad"
            assert "Rendering a notification failed" in caplog.text

    asyncio.run(scenario())


# --- N13: the watcher survives malformed events ---------------------------------------------------


def test_the_watcher_survives_malformed_events_and_records_later_questions(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            payloads = ["event: response.output_text.delta\ndata: {not json\n\n", sse("session.status", "idle"), sse("response.elicitation_resolved", {})]
            for n, payload in enumerate(payloads, 1):
                vault = await engine.create_plan(PROJECT, f"Plan {n}", DESCRIPTION)
                session = vault.read_spec().session_id
                fake.streams[session] = payload
                await asyncio.sleep(0.2)
                fake.sessions[session]["pending_elicitations"] = [QUESTION]
                await until(lambda: vault.read_spec().question is not None)
                fake.streams.pop(session)

    asyncio.run(scenario())


# --- N29: questions from a stale session are ignored ------------------------------------------------


def test_a_question_from_the_previous_review_s_evaluator_is_ignored(project, fake):
    async def scenario():
        async with running(project.parent, fake, session_start_attempts=1000, session_start_base_delay=0.05, session_start_max_delay=0.05) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            first = await assigned(app, "CARD-01", "evaluator")
            await evaluate(app, fake, vault, "CARD-01", "rejected")
            await until(lambda: vault.read_card("CARD-01").pending_message is None and vault.read_card("CARD-01").column == "executing")
            fake.script("POST", "/v1/sessions", 503, {"error": {"code": "unavailable", "message": "down"}})
            await generate(app, fake, vault, "CARD-01", "Second try.")
            await until(lambda: vault.read_card("CARD-01").column == "reviewing")  # its evaluator is still being started
            engine.watcher.watch(first)
            fake.sessions[first]["pending_elicitations"] = [APPROVAL]
            await asyncio.sleep(0.4)
            assert vault.read_card("CARD-01").question is None
            fake.overrides.clear()

    asyncio.run(scenario())


# --- Iteration 6: E1-E9 ---------------------------------------------------------------------------

import omnimaestro.notifications as notifications_module  # noqa: E402
from omnimaestro.gitops import GitError  # noqa: E402
from test_engine_cards import FakePullRequests, assert_published_once  # noqa: E402


def failing_commits(app, transition: str) -> list:
    """`commit_vault` fails for `transition` while the returned flag list is non-empty (e.g. a stale index.lock)."""
    git, flag = app.state.registry.gits[PROJECT], [True]
    commit = git.commit_vault

    def flaky(plan, name, card_id=None):
        if name == transition and flag:
            raise GitError("git commit failed: index.lock exists")
        return commit(plan, name, card_id)

    git.commit_vault = flaky
    return flag


def running_sessions(fake) -> int:
    return sum(1 for s in fake.sessions.values() if s.get("status") == "running")


def test_the_plan_is_published_only_after_its_owed_done_commit_and_later_commits_are_pushed(project, fake):
    remote, prs = project.parent.parent / "remote.git", FakePullRequests()

    async def scenario():
        async with running(project.parent, fake, prs=prs, tick_interval=0.1, session_start_attempts=2) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await assigned(app, "CARD-03")
            await finish(app, fake, vault, "CARD-01")
            await finish(app, fake, vault, "CARD-03")
            await assigned(app, "CARD-02")
            flag = failing_commits(app, "card_done")
            await finish(app, fake, vault, "CARD-02")
            await asyncio.sleep(0.5)  # several ticks with the last Done commit owed
            assert prs.created == [] and "PLAN-001: CARD-02 done" not in commits(project)  # its Done commit is still owed
            flag.clear()
            await until(lambda: "plan_published" in kinds(app))
            assert "PLAN-001: CARD-02 done" in commits(project)
            # A commit made after the PR (e.g. an owed one) is pushed by the tick.
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            (vault.path / "notes.md").write_text("late\n")
            out(worktree, "add", "-A")
            out(worktree, "-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-q", "-m", "late commit")
            await until(lambda: subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "omnimaestro/plan-001"], capture_output=True, text=True).stdout.strip()
                        == out(project, "rev-parse", "omnimaestro/plan-001"))

    asyncio.run(scenario())
    assert_published_once(project, remote, prs)


def test_a_failed_interrupt_keeps_the_blocked_card_s_slot_until_it_succeeds(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", executing_timeout=0.3, tick_interval=0.1) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            fake.script("POST", f"/v1/sessions/{generator}/events", 503, {"error": {"code": "unavailable", "message": "busy"}})
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await asyncio.sleep(0.5)
            assert vault.read_card("CARD-03").column == "backlog" and app.state.engine.active_sessions() == 1  # its agent may still run
            fake.overrides.clear()
            await assigned(app, "CARD-03")  # once the interrupt went through
            assert vault.read_card("CARD-01").pending_interrupt is None and running_sessions(fake) == 1

    asyncio.run(scenario())


def test_a_card_blocked_while_its_runner_is_being_relaunched_is_not_redispatched(project, fake, monkeypatch):
    monkeypatch.setattr(engine_module, "RUNNER_TIMEOUT", 1.0)
    monkeypatch.setattr(engine_module, "RUNNER_POLL", 0.1)

    async def scenario():
        async with running(project.parent, fake, executing_timeout=0.5, tick_interval=0.1) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            fake.sessions[generator]["runner_online"] = False
            fake.script("POST", f"/v1/hosts/{HOST_ID}/runners", 200, {"runner_id": "runner_slow", "status": "launching"})
            fake.script("GET", "/v1/runners/runner_slow/status", 200, {"runner_id": "runner_slow", "online": False})  # never comes up
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")  # the stage timer, during the relaunch
            await asyncio.sleep(3.0)  # the relaunch gives up meanwhile (and any redispatch would have happened)
            card = vault.read_card("CARD-01")
            assert (card.attention, card.generator_session_id) == ("blocked", generator) and assignments(app, "CARD-01") == [generator]
            assert fake.sessions[generator]["archived"] is False

    asyncio.run(scenario())


def test_an_unreadable_active_card_keeps_its_slot(project, fake):
    async def first_run():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            return vault

    vault = asyncio.run(first_run())
    path = vault.card_path("CARD-01")
    path.write_text(path.read_text().replace("## References", "## Refs"))  # hand edit while its generator runs

    async def restart():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            await until(lambda: str(path) in app.state.index.errors)
            await asyncio.sleep(0.5)
            assert vault.read_card("CARD-03").column == "backlog" and app.state.engine.active_sessions() == 1

    asyncio.run(restart())


def test_a_persistent_git_error_on_the_blocked_commit_blocks_once_and_emails_once(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink), tick_interval=0.1, session_start_attempts=2) as app:
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            flag = failing_commits(app, "card_blocked")
            for n in (1, 2, 3):
                await generate(app, fake, vault, "CARD-01", f"Try {n}.")
                await assigned(app, "CARD-01", "evaluator", n)
                await evaluate(app, fake, vault, "CARD-01", "rejected")
                if n < 3:
                    await until(lambda: vault.read_card("CARD-01").pending_message is None and len(messages(fake, generator)) == n + 1)
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await asyncio.sleep(0.5)
            card = vault.read_card("CARD-01")
            assert [e.text for e in card.log if e.kind == "blocked"] == ["3 iterations without approval; in the last one the evaluator rejected the card."]
            assert kinds(app).count("card_blocked") == 1 and card_emails(smtp_sink) == [f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A"]
            flag.clear()
            await until(lambda: "PLAN-001: CARD-01 blocked" in commits(project))

    asyncio.run(scenario())


def test_an_email_counts_only_once_actually_sent(project, fake, smtp_sink, monkeypatch):
    monkeypatch.setattr(notifications_module, "SEND_RETRY_DELAY", 0.01)
    send, down = notifications_module.SmtpChannel.send, [True]

    def flaky(self, notification):
        if down:
            raise ConnectionRefusedError(61, "Connection refused (SMTP down)")
        return send(self, notification)

    monkeypatch.setattr(notifications_module.SmtpChannel, "send", flaky)

    async def scenario():
        retries = {"session_start_attempts": 200, "session_start_base_delay": 0.01, "session_start_max_delay": 0.02}  # outlast the outage
        async with running(project.parent, fake, *smtp_args(smtp_sink), executing_timeout=0.3, tick_interval=0.1, **retries) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            fake.reply(vault.read_spec().session_id, "SPEC submitted.")
            await asyncio.sleep(0.3)
            assert smtp_sink.messages == [] and vault.read_spec().pending_email  # still owed
            down.clear()
            await until(lambda: [m["Subject"] for m in smtp_sink.messages] == [f"[Omnimaestro] {PROJECT} PLAN-001 SPEC submitted for review"])
            await until(lambda: vault.read_spec().pending_email is None)

            down.append(True)
            await engine.approve(PROJECT, 1, "SPEC")
            await mcp(app, vault.read_plan().session_id, "plan_submit", DAG_PLAN)
            fake.reply(vault.read_plan().session_id, "PLAN submitted.")
            down.clear()
            await until(lambda: len(smtp_sink.messages) == 2 and vault.read_plan().pending_email is None)
            await engine.approve(PROJECT, 1, "PLAN")
            down.append(True)
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await asyncio.sleep(0.3)
            assert card_emails(smtp_sink) == [] and vault.read_card("CARD-01").pending_email  # the email is still owed
            await until(lambda: "PLAN-001: CARD-01 blocked" in commits(project))  # the commit never waits for the email
            down.clear()
            await until(lambda: f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A" in card_emails(smtp_sink))
            await until(lambda: vault.read_card("CARD-01").pending_email is None)
            assert card_emails(smtp_sink).count(f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A") == 1

    asyncio.run(scenario())


def test_retry_keeps_a_pending_question_and_its_timeout_waits_for_the_user(project, fake):
    async def scenario():
        async with running(project.parent, fake, executing_timeout=0.3) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            await until(lambda: any(r.json.get("type") == "interrupt" for r in fake.calls("POST", f"/v1/sessions/{generator}/events")))
            await asyncio.sleep(0.1)
            engine.watcher.watch(generator)
            fake.sessions[generator]["pending_elicitations"] = [QUESTION]
            await until(lambda: vault.read_card("CARD-01").question is not None)
            await engine.retry(PROJECT, 1, "CARD-01")
            assert vault.read_card("CARD-01").attention == "question"
            await asyncio.sleep(0.9)  # three timeouts: the user is still asked
            card = vault.read_card("CARD-01")
            assert (card.column, card.attention) == ("executing", "question")

    asyncio.run(scenario())


def test_every_new_session_goes_through_the_global_limit(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", executing_timeout=0.3, tick_interval=0.1) as app:
            engine, samples = app.state.engine, []

            async def monitor():
                while True:
                    samples.append((running_sessions(fake), engine.active_sessions()))
                    await asyncio.sleep(0.005)

            watch = asyncio.create_task(monitor())
            first = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            second = await engine.create_plan(PROJECT, "Second", "Plan two.")  # no free slot: its specifier waits
            assert second.read_spec().session_id is None
            await until(lambda: first.read_card("CARD-01").attention == "blocked")
            engine.config = engine.config.__class__(**{**engine.config.__dict__, "executing_timeout": 3600.0})
            await assigned(app, "CARD-03")  # the freed slot: the oldest Plan's Backlog first
            await engine.retry(PROJECT, 1, "CARD-01")  # no free slot: waits
            assert first.read_card("CARD-01").awaiting_slot is True and len(assignments(app, "CARD-01")) == 1
            generator = first.read_card("CARD-01").generator_session_id
            sent = len(messages(fake, generator))
            await finish(app, fake, first, "CARD-03")
            await until(lambda: len(messages(fake, generator)) == sent + 1)  # the retried card gets the slot
            assert second.read_spec().session_id is None
            await finish(app, fake, first, "CARD-01")
            await assigned(app, "CARD-02")
            assert second.read_spec().session_id is None
            await finish(app, fake, first, "CARD-02")
            await until(lambda: second.read_spec().session_id is not None)  # last: the newer Plan's specifier
            watch.cancel()
            assert max(r for r, _ in samples) == 1 and max(a for _, a in samples) == 1

    asyncio.run(scenario())


def test_an_owed_commit_retrying_never_stalls_the_reconciliation_of_other_cards(project, fake, monkeypatch):
    import omnimaestro.gitops as gitops_module

    commit, failing = gitops_module.ProjectGit.commit_vault, [True]

    def flaky(self, plan, name, card_id=None):
        if name == "card_done" and failing:
            raise GitError("git commit failed: index.lock exists")
        return commit(self, plan, name, card_id)

    monkeypatch.setattr(gitops_module.ProjectGit, "commit_vault", flaky)  # also during the next startup
    config = {"session_start_attempts": 400, "session_start_base_delay": 0.05, "session_start_max_delay": 0.05}

    async def first_run():
        async with running(project.parent, fake, session_start_attempts=1) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await finish(app, fake, vault, "CARD-01")  # its Done commit stays owed
            return vault, await assigned(app, "CARD-02")

    vault, b = asyncio.run(first_run())
    del fake.sessions[b]  # lost while Omnimaestro was down

    async def restart():
        async with running(project.parent, fake, tick_interval=0.1, **config) as app:  # A's commit retries take about 20 s
            new = await assigned(app, "CARD-02")
            assert new != b and "PLAN-001: CARD-01 done" not in commits(project)  # A's commit is still being retried
            failing.clear()

    asyncio.run(restart())


# --- Iteration 7: G1-G7 ---------------------------------------------------------------------------

import threading  # noqa: E402


def tool_items(n: int) -> list[dict]:
    return [{"id": f"item_tool_{k}", "type": "function_call" if k % 2 == 0 else "function_call_output"} for k in range(n)]


def test_retrying_a_card_whose_evaluator_interrupt_failed_waits_for_a_slot(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", reviewing_timeout=0.3, tick_interval=0.1) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            await generate(app, fake, vault, "CARD-01")
            evaluator = await assigned(app, "CARD-01", "evaluator")
            fake.script("POST", f"/v1/sessions/{evaluator}/events", 503, {"error": {"code": "unavailable", "message": "busy"}})
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            sent = len(messages(fake, generator))
            await engine.retry(PROJECT, 1, "CARD-01")  # the evaluator may still run: the generator needs a slot of its own
            await asyncio.sleep(0.4)
            card = vault.read_card("CARD-01")
            assert (card.awaiting_slot, card.pending_interrupt) == (True, evaluator) and len(messages(fake, generator)) == sent
            assert running_sessions(fake) == 1 and engine.active_sessions() == 1
            fake.overrides.clear()
            await until(lambda: len(messages(fake, generator)) == sent + 1)  # once the evaluator's turn is stopped
            assert vault.read_card("CARD-01").pending_interrupt is None and running_sessions(fake) == 1

    asyncio.run(scenario())


def test_a_permanently_failing_email_never_holds_the_commit_push_or_pr(project, fake, smtp_sink, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="omnimaestro.engine")
    monkeypatch.setattr(notifications_module, "SEND_RETRY_DELAY", 0.01)

    def down(self, notification):
        raise ConnectionRefusedError(61, "Connection refused (SMTP unreachable)")

    monkeypatch.setattr(notifications_module.SmtpChannel, "send", down)
    remote, prs = project.parent.parent / "remote.git", FakePullRequests()

    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink), prs=prs, session_start_attempts=2) as app:
            vault = await to_backlog(app, fake)
            await assigned(app, "CARD-01")
            await assigned(app, "CARD-03")
            await finish(app, fake, vault, "CARD-01")
            await finish(app, fake, vault, "CARD-03")
            await assigned(app, "CARD-02")
            await finish(app, fake, vault, "CARD-02")
            await until(lambda: "plan_published" in kinds(app))
            assert {f"PLAN-001: {card} done" for card in ("CARD-01", "CARD-02", "CARD-03")} <= set(commits(project))
            await until(lambda: all(vault.read_card(card).pending_email is None for card in ("CARD-01", "CARD-02", "CARD-03")))
            assert "given up" in caplog.text and smtp_sink.messages == []

    asyncio.run(scenario())
    assert_published_once(project, remote, prs)


def test_a_busy_session_with_a_long_tool_only_history_is_never_briefed_again(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await to_backlog(app, fake)
            return vault, await assigned(app, "CARD-01"), await assigned(app, "CARD-03")

    vault, a, c = asyncio.run(first_run())
    # Both are mid-turn with 150 tool items since their first message (beyond the 100-item snapshot window).
    for session in (a, c):
        fake.sessions[session]["items"] += tool_items(150)
        fake.sessions[session]["status"] = "running"
    vault.update_card("CARD-03", _set(briefed_sessions=[]))  # C was briefed before the record existed (legacy)
    sent = {session: len(messages(fake, session)) for session in (a, c)}

    async def restart():
        async with running(project.parent, fake, tick_interval=0.1):
            await asyncio.sleep(0.6)  # startup and several ticks
            assert {session: len(messages(fake, session)) for session in (a, c)} == sent

    asyncio.run(restart())


def test_regenerating_a_document_whose_session_is_gone_waits_for_a_slot(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1", tick_interval=0.1) as app:
            engine = app.state.engine
            first = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = first.read_spec().session_id
            await mcp(app, specifier, "spec_submit", SPEC_BODY)  # under review: its slot is free
            fake.reply(specifier, "SPEC submitted.")
            second = await engine.create_plan(PROJECT, "Second", "Plan two.")  # takes the only slot
            other = second.read_spec().session_id
            del fake.sessions[specifier]  # the first SPEC's session is gone
            sessions = len(fake.calls("POST", "/v1/sessions"))
            await engine.regenerate(PROJECT, 1, "SPEC", "Add retries.")
            await asyncio.sleep(0.4)
            spec = first.read_spec()
            assert (spec.session_id, spec.pending_message) == (None, "Add retries.") and len(fake.calls("POST", "/v1/sessions")) == sessions
            await mcp(app, other, "spec_submit", SPEC_BODY)  # the slot frees
            await until(lambda: first.read_spec().session_id is not None and first.read_spec().pending_message is None)
            new = first.read_spec().session_id
            assert messages(fake, new)[0].startswith("# Omnimaestro SPECIFIER assignment") and messages(fake, new)[0].endswith("Add retries.")

    asyncio.run(scenario())


def test_a_question_whose_event_was_lost_on_a_connected_stream_is_recorded_by_the_tick(project, fake):
    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            engine = app.state.engine
            vault = await to_backlog(app, fake)
            generator = await assigned(app, "CARD-01")
            engine.watcher.reconnect_delay = 1000  # the stream stays "connected" and silent from now on
            await asyncio.sleep(0.2)
            fake.sessions[generator]["pending_elicitations"] = [APPROVAL]
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            assert vault.read_card("CARD-01").question["elicitation_id"] == APPROVAL["elicitation_id"]

    asyncio.run(scenario())


def test_a_planner_turn_end_lost_on_a_connected_stream_is_reprompted_by_the_tick(project, fake):
    async def scenario():
        async with running(project.parent, fake, tick_interval=0.1) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            planner = vault.read_plan().session_id
            engine.watcher.reconnect_delay = 1000
            await asyncio.sleep(0.2)
            fake.reply(planner, "I wrote the PLAN.")  # but no plan_submit, and its idle event never arrives
            await until(lambda: len(messages(fake, planner)) == 2)
            assert messages(fake, planner)[-1].startswith(REPROMPT)

    asyncio.run(scenario())


def test_a_second_block_while_the_first_email_is_sending_gets_its_own_email(project, fake, smtp_sink, monkeypatch):
    send, gate, calls = notifications_module.SmtpChannel.send, threading.Event(), []

    def slow_first(self, notification):
        calls.append(notification.subject)
        if len(calls) == 1 and "blocked" in notification.subject:
            gate.wait(10)
        return send(self, notification)

    monkeypatch.setattr(notifications_module.SmtpChannel, "send", slow_first)

    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink), executing_timeout=0.3) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            await until(lambda: len(smtp_sink.messages) == 1)
            calls.clear()
            await engine.approve(PROJECT, 1, "SPEC")
            await mcp(app, vault.read_plan().session_id, "plan_submit", DAG_PLAN)
            await until(lambda: len(smtp_sink.messages) == 2)
            calls.clear()
            await engine.approve(PROJECT, 1, "PLAN")
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")  # its email is stuck sending
            await until(lambda: calls)
            await engine.retry(PROJECT, 1, "CARD-01")
            await until(lambda: kinds(app).count("card_blocked") >= 3)  # CARD-01 twice, CARD-03 once
            await until(lambda: vault.read_card("CARD-01").attention == "blocked")
            gate.set()
            await until(lambda: card_emails(smtp_sink).count(f"[Omnimaestro] {PROJECT} PLAN-001 CARD-01 blocked: A") == 2)
            await until(lambda: vault.read_card("CARD-01").pending_email is None)

    asyncio.run(scenario())
