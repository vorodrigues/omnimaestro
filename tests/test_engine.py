"""Engine, Specification and Planning: create Plan, Approve/Regenerate/Reject, chat and agent questions, against the fake Omnigent."""

import asyncio
import subprocess
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest

from fake_omnigent import FakeOmnigent
from omnimaestro.agent_context import planner_message, specifier_message
from omnimaestro.agents import MCP_PATH, PLANNER, SESSION_HEADER, SPECIFIER, register
from omnimaestro.app import create_app
from omnimaestro.cli import parse_config
from omnimaestro.engine import EngineError
from omnimaestro.events import Event
from omnimaestro.omnigent_client import OmnigentClient
from omnimaestro.plan_parser import PlanValidationError
from omnimaestro.projects import discover_projects
from plan_samples import VALID_PLAN, replace_once
from test_gitops import FakePullRequests

PROJECT = "with-remote"
TITLE = "Ingestão de pedidos"
DESCRIPTION = "Carregar os pedidos na camada bronze."
SPEC_BODY = "# SPEC — Ingestão\n\n## Objetivo\n\nCarregar os pedidos.\n"
QUESTION = {
    "elicitation_id": "elicit_claude_222a26dfa1b57850b64e9e970e05ea17",
    "params": {
        "mode": "form",
        "message": "Claude has a question",
        "tool_name": "AskUserQuestion",
        "ask_user_question": {
            "questions": [
                {
                    "question": "Qual catálogo usar?",
                    "header": "Catalog",
                    "multiSelect": False,
                    "options": [{"label": "main", "description": "Catálogo padrão"}, {"label": "dev", "description": "Sandbox"}],
                },
                {"question": "Which checks?", "header": "Checks", "multiSelect": True, "options": [{"label": "Row count"}, {"label": "Schema"}]},
            ]
        },
    },
}
APPROVAL = {"elicitation_id": "elicit_claude_approval_1", "params": {"mode": "form", "message": "Allow Bash: rm -rf build?", "tool_name": "Bash"}}


def out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def project(root) -> Path:
    """`with-remote` with a commit on `main`, pushed to its bare remote."""
    repo = root / PROJECT
    (repo / "code.txt").write_text("line 1\n")
    out(repo, "add", "-A")
    out(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-q", "-m", "initial")
    out(repo, "push", "-q", "origin", "main")
    return repo


@pytest.fixture
def fake():
    fake = FakeOmnigent()
    fake.url = fake.start()
    yield fake
    fake.stop()


@asynccontextmanager
async def running(root: Path, fake: FakeOmnigent, *extra: str, prs: FakePullRequests | None = None, **config):
    """The app with its lifespan (engine + session watcher) on this loop; Omnigent set up as at startup.

    `config` overrides Config fields (tiny backoff by default); PRs always go to a fake provider (`app.state.prs`).
    """
    projects = discover_projects(root)
    app = create_app(parse_config(["--root", str(root), "--omnigent-url", fake.url, *extra]), projects)
    # These tests cover the event-driven engine, until Phase 10 removes it (tests/test_core*.py cover the new one).
    app.state.config = replace(app.state.config, **{"engine": "legacy", "session_start_base_delay": 0.01, "session_start_max_delay": 0.05, **config})
    app.state.prs = prs or FakePullRequests()
    for git in app.state.registry.gits.values():
        git.prs = app.state.prs
    async with OmnigentClient(fake.url) as client:
        app.state.omnigent = await register(client, projects, 6868)
    app.state.published = []
    app.state.events.subscribe(app.state.published.append)
    async with app.router.lifespan_context(app):
        app.state.engine.watcher.reconnect_delay = 0.05
        yield app


def smtp_args(sink) -> list[str]:
    return ["--smtp-host", sink.host, "--smtp-port", str(sink.port), "--smtp-from", "omnimaestro@example.com", "--smtp-to", "me@example.com"]


async def tool(app, session: str, name: str, arguments: dict) -> dict:
    """One MCP tools/call with the agent's session header, as Claude Code sends it."""
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1") as http:
        response = await http.post(MCP_PATH, json=request, headers={SESSION_HEADER: session})
    return response.json()["result"]


async def mcp(app, session: str, name: str, content: str) -> dict:
    return await tool(app, session, name, {"content": content})


async def until(predicate, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not met in time"
        await asyncio.sleep(0.05)


def messages(fake: FakeOmnigent, session: str) -> list[str]:
    return [r.json["data"]["content"][0]["text"] for r in fake.calls("POST", f"/v1/sessions/{session}/events") if r.json.get("type") == "message"]


def kinds(app) -> list[str]:
    return [event.kind for event in app.state.published]


def assignments(app, card: str, role: str = "generator") -> list[str]:
    return [e.session for e in app.state.published if e.kind == "card_assigned" and e.card == card and e.data["role"] == role]


async def assigned(app, card: str, role: str = "generator", n: int = 1) -> str:
    """The n-th session assigned to `card` in `role`, once it got its first message."""
    await until(lambda: len(assignments(app, card, role)) >= n)
    return assignments(app, card, role)[n - 1]


async def to_plan_review(app, fake) -> tuple:
    """Create a Plan, submit and approve its SPEC, submit its PLAN; returns (vault, specifier, planner)."""
    engine = app.state.engine
    vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
    specifier = vault.read_spec().session_id
    assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
    await engine.approve(PROJECT, vault.number, "SPEC")
    planner = vault.read_plan().session_id
    assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
    return vault, specifier, planner


# --- Full flow ------------------------------------------------------------------


def test_create_plan_spec_submit_approve_plan_submit_approve(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine, setup = app.state.engine, app.state.omnigent
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            spec = vault.read_spec()
            assert vault.path == worktree / ".omnimaestro" / "plans" / "PLAN-001-ingestao-de-pedidos"
            assert (spec.status, spec.title, spec.body) == ("under_development", TITLE, "")
            session = fake.sessions[spec.session_id]
            assert (session["agent_id"], session["project_id"], session["host_id"]) == (setup.agent_ids[SPECIFIER], setup.project_ids[PROJECT], setup.host_id)
            assert session["workspace"] == str(worktree.resolve())
            assert out(project, "rev-parse", "--abbrev-ref", "omnimaestro/plan-001") == "omnimaestro/plan-001"
            assert messages(fake, spec.session_id) == [specifier_message(app.state.registry.projects[PROJECT], vault, worktree, TITLE, DESCRIPTION)]
            [indexed] = app.state.registry.index.plans()
            assert (indexed["title"], indexed["spec_status"], indexed["spec_attention"]) == (TITLE, "under_development", "none")

            assert (await mcp(app, spec.session_id, "spec_submit", SPEC_BODY))["isError"] is False
            assert app.state.registry.index.plans()[0]["spec_status"] == "under_review"  # highlight
            await engine.approve(PROJECT, 1, "SPEC")
            planner = vault.read_plan()
            assert vault.read_spec().status == "approved" and planner.status == "under_development"
            session = fake.sessions[planner.session_id]
            assert (session["agent_id"], session["workspace"]) == (setup.agent_ids[PLANNER], str(worktree.resolve()))
            assert messages(fake, planner.session_id) == [planner_message(app.state.registry.projects[PROJECT], vault, worktree)]

            assert (await mcp(app, planner.session_id, "plan_submit", VALID_PLAN))["isError"] is False
            assert app.state.registry.index.plans()[0]["plan_status"] == "under_review"
            await engine.approve(PROJECT, 1, "PLAN")
            generator = await assigned(app, "CARD-01")  # the Backlog is dispatched (Phase 8)
            assert engine.watcher.watching == {generator}
            assert kinds(app) == [
                "plan_created", "spec_submitted", "spec_approved", "planning_started", "plan_submitted", "plan_approved", "card_dispatched", "card_assigned",
            ]
            return vault, worktree

    vault, worktree = asyncio.run(scenario())  # the lifespan shutdown waits for the emails

    assert (vault.read_spec().status, vault.read_plan().status) == ("approved", "approved")
    assert [(c.id, c.column) for c in vault.list_cards()] == [("CARD-01", "executing"), ("CARD-02", "backlog"), ("CARD-03", "backlog")]
    assert out(project, "log", "--format=%s", "main..omnimaestro/plan-001").splitlines() == ["PLAN-001: PLAN approved", "PLAN-001: SPEC approved"]
    # Only the dispatched card changed since, committed at its next transition.
    assert out(worktree, "status", "--porcelain") == f"M {vault.card_path('CARD-01').relative_to(worktree)}"
    assert [m["Subject"] for m in smtp_sink.messages] == [
        f"[Omnimaestro] {PROJECT} PLAN-001 SPEC submitted for review",
        f"[Omnimaestro] {PROJECT} PLAN-001 PLAN submitted for review",
    ]


# --- Regenerate -------------------------------------------------------------------


def test_regenerate_needs_instructions_and_sends_exactly_them_to_the_responsible_session(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = vault.read_spec().session_id
            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            before = len(fake.requests)
            for missing in ("", "   \n"):
                with pytest.raises(EngineError, match="needs instructions"):
                    await engine.regenerate(PROJECT, 1, "SPEC", missing, edits="# ignored")
            assert not [r for r in fake.requests[before:] if r.method == "POST"]
            assert (vault.read_spec().status, vault.read_spec().body) == ("under_review", SPEC_BODY)

            instructions = "  Add a section on retries.\nKeep it short.  "
            await engine.regenerate(PROJECT, 1, "SPEC", instructions, edits="# SPEC edited by the user\n")
            spec = vault.read_spec()
            assert (spec.status, spec.body) == ("under_development", "# SPEC edited by the user\n")
            assert messages(fake, specifier)[-1] == instructions

            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            planner = vault.read_plan().session_id
            await mcp(app, planner, "plan_submit", VALID_PLAN)
            with pytest.raises(EngineError, match="needs instructions"):
                await engine.regenerate(PROJECT, 1, "PLAN", "")
            edited = replace_once(VALID_PLAN, "# PLAN — Exemplo", "# PLAN — Exemplo (edited)")
            await engine.regenerate(PROJECT, 1, "PLAN", "Split CARD-02 in two.", edits=edited)
            plan = vault.read_plan()
            assert (plan.status, plan.body, plan.session_id) == ("under_development", edited, planner)
            assert messages(fake, planner)[-1] == "Split CARD-02 in two."
            # The planner session is reused: still one specifier and one planner session.
            assert len(fake.calls("POST", "/v1/sessions")) == 2
            assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
            assert kinds(app).count("regenerated") == 2

    asyncio.run(scenario())


# --- Approve ----------------------------------------------------------------------


def test_approve_saves_the_edits_in_the_committed_files(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            with pytest.raises(EngineError, match="under_development"):
                await engine.approve(PROJECT, 1, "SPEC")
            await mcp(app, vault.read_spec().session_id, "spec_submit", SPEC_BODY)
            spec_edits = SPEC_BODY + "\n## Edited by the user\n"
            await engine.approve(PROJECT, 1, "SPEC", edits=spec_edits)
            assert vault.read_spec().body == spec_edits

            await mcp(app, vault.read_plan().session_id, "plan_submit", VALID_PLAN)
            with pytest.raises(PlanValidationError):
                await engine.approve(PROJECT, 1, "PLAN", edits="# PLAN without structure\n")
            assert vault.read_plan().status == "under_review" and vault.list_cards() == []
            plan_edits = replace_once(VALID_PLAN, "### CARD-03: UI", "### CARD-03: Board UI")
            await engine.approve(PROJECT, 1, "PLAN", edits=plan_edits)
            assert vault.read_plan().body == plan_edits
            assert vault.read_card("CARD-03").title == "Board UI"
            with pytest.raises(EngineError, match="approved"):
                await engine.approve(PROJECT, 1, "PLAN")
            return vault

    vault = asyncio.run(scenario())
    relative = vault.path.relative_to(vault.path.parents[2]).as_posix()
    assert out(vault.path, "show", f"omnimaestro/plan-001~1:{relative}/SPEC.md").endswith("## Edited by the user")
    assert "### CARD-03: Board UI" in out(vault.path, "show", f"omnimaestro/plan-001:{relative}/PLAN.md")
    assert "# CARD-03: Board UI" in out(vault.path, "show", f"omnimaestro/plan-001:{relative}/cards/CARD-03-board-ui.md")


# --- Reject -----------------------------------------------------------------------


def test_reject_leaves_no_file_worktree_or_branch_and_archives_every_session(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault, specifier, planner = await to_plan_review(app, fake)
            await engine.approve(PROJECT, 1, "PLAN")
            generator = await assigned(app, "CARD-01")
            worktree = app.state.registry.gits[PROJECT].card_worktree(1, "CARD-01")
            evaluator = (await engine.client.create_session(agent_id="e", project_id="p", host_id="h", workspace=worktree, title="eval"))["id"]

            def assign(card):
                card.column, card.evaluator_session_ids = "reviewing", ["deleted-in-omnigent", evaluator]

            vault.update_card("CARD-01", assign)
            await engine.reject(PROJECT, 1)
            return vault, [specifier, planner, generator, evaluator], app

    vault, sessions, app = asyncio.run(scenario())

    assert all(fake.sessions[s]["archived"] is True for s in sessions)
    assert {r.path.split("/")[3] for r in fake.calls("PATCH")} == {*sessions, "deleted-in-omnigent"}
    assert not vault.path.exists()
    assert out(project, "for-each-ref", "--format=%(refname:short)", "refs/heads/omnimaestro/") == ""
    assert out(project, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not app.state.registry.gits[PROJECT].plan_worktree(1).exists()
    assert app.state.registry.index.plans() == [] and app.state.registry.index.cards() == []
    assert app.state.published[-1] == Event("plan_rejected", PROJECT, 1, None, None, {"sessions": [*sessions[:3], "deleted-in-omnigent", sessions[3]]})


def test_without_vault_versioning_the_vault_stays_in_the_main_checkout(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--no-vault-versioning") as app:
            vault, *_ = await to_plan_review(app, fake)
            await app.state.engine.approve(PROJECT, 1, "PLAN")
            await assigned(app, "CARD-01")
            assert vault.path.parent == project / ".omnimaestro" / "plans"
            assert fake.sessions[vault.read_spec().session_id]["workspace"] == str(app.state.registry.gits[PROJECT].plan_worktree(1).resolve())
            assert out(project, "rev-list", "--count", "main..omnimaestro/plan-001") == "0"
            await app.state.engine.reject(PROJECT, 1)
            return vault

    vault = asyncio.run(scenario())
    assert not vault.path.exists()
    assert out(project, "for-each-ref", "--format=%(refname:short)", "refs/heads/omnimaestro/") == ""


# --- Chat -------------------------------------------------------------------------


def test_chat_goes_to_the_current_session_of_the_card(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault, specifier, planner = await to_plan_review(app, fake)
            await engine.approve(PROJECT, 1, "PLAN")
            generator = await assigned(app, "CARD-01")
            with pytest.raises(EngineError, match="no agent session"):
                await engine.chat(PROJECT, 1, "CARD-02", "hello")
            fake.sessions.update({sid: {"id": sid} for sid in ("gen-2", "eval-1", "eval-2")})
            vault.update_card("CARD-02", lambda card: [setattr(card, "column", "reviewing"), setattr(card, "generator_session_id", "gen-2"),
                                                      setattr(card, "evaluator_session_ids", ["eval-1", "eval-2"])])
            sent = [await engine.chat(PROJECT, 1, card, f"to {card}") for card in ("SPEC", "PLAN", "CARD-01", "CARD-02")]
            assert sent == [specifier, planner, generator, "eval-2"]
            assert messages(fake, specifier)[-1] == "to SPEC" and messages(fake, planner)[-1] == "to PLAN"
            with pytest.raises(EngineError, match="Empty"):
                await engine.chat(PROJECT, 1, "SPEC", "  ")

    asyncio.run(scenario())


# --- Agent questions --------------------------------------------------------------


def test_an_elicitation_becomes_a_question_on_the_card_with_an_email_and_the_answer_reaches_the_session(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = vault.read_spec().session_id
            fake.sessions[specifier]["pending_elicitations"].append(QUESTION)

            await until(lambda: vault.read_spec().attention == "question")
            spec = vault.read_spec()
            assert spec.question == {"session_id": specifier, **QUESTION}
            assert app.state.registry.index.plans()[0]["spec_attention"] == "question"
            await until(lambda: len(smtp_sink.messages) == 1)
            email = smtp_sink.messages[0]
            assert email["Subject"] == f"[Omnimaestro] {PROJECT} PLAN-001 SPEC: the agent has a question"
            assert all(text in email.get_content() for text in ("Qual catálogo usar?", "- main: Catálogo padrão", "Which checks?", "- Schema"))

            with pytest.raises(EngineError, match="Answer every question"):
                await engine.answer(PROJECT, 1, "SPEC", {"Qual catálogo usar?": "main"})
            answer = {"Qual catálogo usar?": "Outro: o catálogo `ops`", "Which checks?": ["Row count", "Schema"]}
            assert await engine.answer(PROJECT, 1, "SPEC", answer) is True
            [resolve] = fake.calls("POST", f"/v1/sessions/{specifier}/elicitations/{QUESTION['elicitation_id']}/resolve")
            assert resolve.json == {"action": "accept", "content": answer}
            spec = vault.read_spec()
            assert (spec.attention, spec.question) == ("none", None)
            assert app.state.registry.index.plans()[0]["spec_attention"] == "none"
            await asyncio.sleep(0.3)  # the watcher reconnects several times: the question is not asked again
            assert vault.read_spec().attention == "none" and len(smtp_sink.messages) == 1
            with pytest.raises(EngineError, match="no pending question"):
                await engine.answer(PROJECT, 1, "SPEC", answer)
            assert kinds(app) == ["plan_created", "question_asked", "question_answered"]

    asyncio.run(scenario())


def test_card_sessions_use_the_same_question_flow_for_tool_approvals(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault, *_ = await to_plan_review(app, fake)
            await engine.approve(PROJECT, 1, "PLAN")
            generator = await assigned(app, "CARD-01")
            fake.sessions[generator]["pending_elicitations"].append(APPROVAL)

            await until(lambda: vault.read_card("CARD-01").attention == "question")
            assert vault.read_card("CARD-01").question == {"session_id": generator, **APPROVAL}
            assert app.state.registry.index.cards(PROJECT, 1)[0]["attention"] == "question"
            assert await engine.answer(PROJECT, 1, "CARD-01", action="decline") is True
            [resolve] = fake.calls("POST", f"/v1/sessions/{generator}/elicitations/{APPROVAL['elicitation_id']}/resolve")
            assert resolve.json == {"action": "decline"}
            assert (vault.read_card("CARD-01").attention, vault.read_card("CARD-01").question) == ("none", None)

            # Answered outside Omnimaestro (e.g. in Omnigent): the question disappears from the card.
            second = {"elicitation_id": "elicit_claude_approval_2", "params": APPROVAL["params"]}
            fake.sessions[generator]["pending_elicitations"].append(second)
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            fake.sessions[generator]["pending_elicitations"].clear()
            await until(lambda: vault.read_card("CARD-01").attention == "none")
            await until(lambda: "question_resolved" in kinds(app))  # published right after the file write
            assert kinds(app)[-4:] == ["question_asked", "question_answered", "question_asked", "question_resolved"]

    asyncio.run(scenario())


def test_a_restart_watches_the_live_sessions_again_without_asking_twice(project, fake, smtp_sink):
    async def first_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            fake.sessions[vault.read_spec().session_id]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_spec().attention == "question")
            return vault.read_spec().session_id

    async def second_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            await until(lambda: app.state.engine.watcher.watching == {specifier})  # startup reconciliation runs in the background
            await asyncio.sleep(0.3)
            assert app.state.registry.index.plans()[0]["spec_attention"] == "question"
            assert "question_asked" not in kinds(app)

    specifier = asyncio.run(first_run())
    asyncio.run(second_run())
    assert len(smtp_sink.messages) == 1
