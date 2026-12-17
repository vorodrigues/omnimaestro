"""The reconciliation engine (omnimaestro.core), Specification and Planning, against the fake Omnigent."""

import asyncio
import subprocess
import time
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
from omnimaestro.core import EngineError
from omnimaestro.omnigent_client import LABEL_KEY, OmnigentClient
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
ANSWER = {"Qual catálogo usar?": "Outro: o catálogo `ops`", "Which checks?": ["Row count", "Schema"]}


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
async def running(root: Path, fake: FakeOmnigent, *extra: str, **config):
    """The app with the reconciliation engine on this loop; fast tick and backoff unless `config` says otherwise."""
    projects = discover_projects(root)
    app = create_app(parse_config(["--root", str(root), "--omnigent-url", fake.url, *extra]), projects)
    defaults = {"tick_interval": 0.1, "session_start_base_delay": 0.01, "session_start_max_delay": 0.05}
    app.state.config = replace(app.state.config, **(defaults | config))
    app.state.prs = FakePullRequests()
    for git in app.state.registry.gits.values():
        git.prs = app.state.prs
    async with OmnigentClient(fake.url) as client:
        app.state.omnigent = await register(client, projects, 6868)
    app.state.published = []
    app.state.events.subscribe(app.state.published.append)
    async with app.router.lifespan_context(app):
        app.state.engine.hints.reconnect_delay = 0.05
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
        await asyncio.sleep(0.02)


def messages(fake: FakeOmnigent, session: str) -> list[str]:
    return [r.json["data"]["content"][0]["text"] for r in fake.calls("POST", f"/v1/sessions/{session}/events") if r.json.get("type") == "message"]


def kinds(app) -> list[str]:
    return [event.kind for event in app.state.published]


def document(vault, label: str):
    return vault.read_spec() if label == "SPEC" else vault.read_plan()


async def briefed(vault, label: str) -> str:
    """The session of the document, once its first message was delivered."""
    def ready() -> bool:
        d = document(vault, label)
        return d is not None and d.session_id is not None and d.briefed_session == d.session_id and not [e for e in d.owed if e.type == "message"]

    await until(ready)
    return document(vault, label).session_id


async def settled(vault, label: str) -> None:
    """Every owed effect of the document is delivered."""
    await until(lambda: not document(vault, label).owed)


async def to_plan_review(app):
    """Create a Plan, submit and approve its SPEC, submit its PLAN; returns (vault, specifier, planner)."""
    engine = app.state.engine
    vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
    specifier = await briefed(vault, "SPEC")
    assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
    await engine.approve(PROJECT, vault.number, "SPEC")
    planner = await briefed(vault, "PLAN")
    assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
    return vault, specifier, planner


# --- Full flow ------------------------------------------------------------------


def test_create_plan_spec_submit_approve_plan_submit_approve(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine, setup = app.state.engine, app.state.omnigent
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            assert vault.path == worktree / ".omnimaestro" / "plans" / "PLAN-001-ingestao-de-pedidos"
            assert out(project, "rev-parse", "--abbrev-ref", "omnimaestro/plan-001") == "omnimaestro/plan-001"
            specifier = await briefed(vault, "SPEC")
            spec = vault.read_spec()
            assert (spec.status, spec.title, spec.body) == ("under_development", TITLE, "")
            session = fake.sessions[specifier]
            assert (session["agent_id"], session["project_id"], session["host_id"]) == (setup.agent_ids[SPECIFIER], setup.project_ids[PROJECT], setup.host_id)
            assert session["workspace"] == str(worktree.resolve()) and session["labels"] == {LABEL_KEY: f"{PROJECT}/PLAN-001/SPEC"}
            assert messages(fake, specifier) == [specifier_message(app.state.registry.projects[PROJECT], vault, worktree, TITLE, DESCRIPTION)]

            assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
            assert app.state.registry.index.plans()[0]["spec_status"] == "under_review"  # highlight
            await engine.approve(PROJECT, 1, "SPEC")
            assert vault.read_spec().status == "approved" and vault.read_plan().status == "under_development"
            planner = await briefed(vault, "PLAN")
            session = fake.sessions[planner]
            assert (session["agent_id"], session["workspace"], session["labels"]) == (setup.agent_ids[PLANNER], str(worktree.resolve()), {LABEL_KEY: f"{PROJECT}/PLAN-001/PLAN"})
            assert messages(fake, planner) == [planner_message(app.state.registry.projects[PROJECT], vault, worktree)]

            assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
            assert app.state.registry.index.plans()[0]["plan_status"] == "under_review"
            await engine.approve(PROJECT, 1, "PLAN")
            await settled(vault, "SPEC")
            await settled(vault, "PLAN")
            # Card events aside: from Phase 9 the Backlog is dispatched at once (CARD-01 has no dependency).
            assert [e.kind for e in app.state.published if e.card in (None, "SPEC", "PLAN")] == [
                "plan_created", "session_started", "spec_submitted", "spec_approved", "session_started", "plan_submitted", "plan_approved",
            ]
            return vault

    vault = asyncio.run(scenario())

    assert (vault.read_spec().status, vault.read_plan().status) == ("approved", "approved")
    assert [(c.id, c.column) for c in vault.list_cards()] == [("CARD-01", "executing"), ("CARD-02", "backlog"), ("CARD-03", "backlog")]
    assert out(project, "log", "--format=%s", "main..omnimaestro/plan-001").splitlines() == ["PLAN-001: PLAN approved", "PLAN-001: SPEC approved"]
    assert [m["Subject"] for m in smtp_sink.messages] == [
        f"[Omnimaestro] {PROJECT} PLAN-001 SPEC submitted for review",
        f"[Omnimaestro] {PROJECT} PLAN-001 PLAN submitted for review",
    ]
    assert SPEC_BODY.strip() in smtp_sink.messages[0].get_content()


# --- Regenerate and Approve ---------------------------------------------------------


def test_regenerate_needs_instructions_and_sends_exactly_them_to_the_responsible_session(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            before = len(fake.requests)
            for missing in ("", "   \n"):
                with pytest.raises(EngineError, match="needs instructions"):
                    await engine.regenerate(PROJECT, 1, "SPEC", missing, edits="# ignored")
            await asyncio.sleep(0.3)
            assert not [r for r in fake.requests[before:] if r.method == "POST"]
            assert (vault.read_spec().status, vault.read_spec().body) == ("under_review", SPEC_BODY)

            instructions = "  Add a section on retries.\nKeep it short.  "
            await engine.regenerate(PROJECT, 1, "SPEC", instructions, edits="# SPEC edited by the user\n")
            spec = vault.read_spec()
            assert (spec.status, spec.body) == ("under_development", "# SPEC edited by the user\n")  # before any delivery
            await settled(vault, "SPEC")
            assert messages(fake, specifier)[-1] == instructions

            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            planner = await briefed(vault, "PLAN")
            await mcp(app, planner, "plan_submit", VALID_PLAN)
            with pytest.raises(EngineError, match="needs instructions"):
                await engine.regenerate(PROJECT, 1, "PLAN", "")
            edited = replace_once(VALID_PLAN, "# PLAN — Exemplo", "# PLAN — Exemplo (edited)")
            await engine.regenerate(PROJECT, 1, "PLAN", "Split CARD-02 in two.", edits=edited)
            plan = vault.read_plan()
            assert (plan.status, plan.body, plan.session_id) == ("under_development", edited, planner)
            await settled(vault, "PLAN")
            assert messages(fake, planner)[-1] == "Split CARD-02 in two."
            # The planner session is reused: still one specifier and one planner session.
            assert len(fake.calls("POST", "/v1/sessions")) == 2
            assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
            assert kinds(app).count("regenerated") == 2

    asyncio.run(scenario())


def test_approve_and_regenerate_store_the_edits_and_a_version_the_user_did_not_see_is_refused(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            with pytest.raises(EngineError, match="under_development"):
                await engine.approve(PROJECT, 1, "SPEC")
            specifier = await briefed(vault, "SPEC")
            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            seen = vault.read_spec().updated_at
            await mcp(app, specifier, "spec_submit", SPEC_BODY + "\nA newer version.\n")  # submitted again after the user opened it
            before = vault.spec_path.read_bytes()
            for action in (engine.approve(PROJECT, 1, "SPEC", expected_updated_at=seen),
                           engine.regenerate(PROJECT, 1, "SPEC", "More detail.", expected_updated_at=seen)):
                with pytest.raises(EngineError, match="changed since it was opened"):
                    await action
            assert vault.spec_path.read_bytes() == before

            spec_edits = SPEC_BODY + "\n## Edited by the user\n"
            await engine.approve(PROJECT, 1, "SPEC", edits=spec_edits, expected_updated_at=vault.read_spec().updated_at)
            assert vault.read_spec().body == spec_edits

            planner = await briefed(vault, "PLAN")
            await mcp(app, planner, "plan_submit", VALID_PLAN)
            with pytest.raises(PlanValidationError):
                await engine.approve(PROJECT, 1, "PLAN", edits="# PLAN without structure\n")
            assert vault.read_plan().status == "under_review" and vault.list_cards() == []
            plan_edits = replace_once(VALID_PLAN, "### CARD-03: UI", "### CARD-03: Board UI")
            await engine.approve(PROJECT, 1, "PLAN", edits=plan_edits, expected_updated_at=vault.read_plan().updated_at)
            assert vault.read_plan().body == plan_edits
            assert vault.read_card("CARD-03").title == "Board UI"
            with pytest.raises(EngineError, match="approved"):
                await engine.approve(PROJECT, 1, "PLAN")
            await settled(vault, "PLAN")
            return vault

    vault = asyncio.run(scenario())
    relative = vault.path.relative_to(vault.path.parents[2]).as_posix()
    assert out(vault.path, "show", f"omnimaestro/plan-001~1:{relative}/SPEC.md").endswith("## Edited by the user")
    assert "### CARD-03: Board UI" in out(vault.path, "show", f"omnimaestro/plan-001:{relative}/PLAN.md")
    assert "# CARD-03: Board UI" in out(vault.path, "show", f"omnimaestro/plan-001:{relative}/cards/CARD-03-board-ui.md")


# --- Reject -------------------------------------------------------------------------


def test_reject_leaves_no_file_worktree_or_branch_and_archives_every_session_even_one_created_during_it(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault, specifier, planner = await to_plan_review(app)
            await engine.approve(PROJECT, 1, "PLAN")
            await settled(vault, "PLAN")
            # A second Plan whose specifier session is being created when its Plan is rejected.
            gate, create = asyncio.Event(), engine.client.create_session
            started = []

            async def slow_create(**kwargs):
                await gate.wait()
                session = await create(**kwargs)
                started.append(session["id"])
                return session

            engine.client.create_session = slow_create
            second = await engine.create_plan(PROJECT, "Second", "Another Plan.")
            await until(lambda: any(e.startswith("start:") for e in engine.inflight))
            await engine.reject(PROJECT, 2)
            await engine.reject(PROJECT, 1)
            assert (vault.path / "REJECTING").exists()  # the intent, written before any effect
            gate.set()
            await until(lambda: kinds(app).count("plan_rejected") == 2)
            await until(lambda: started and fake.sessions[started[0]]["archived"] is True)
            return vault, second, [specifier, planner, started[0]], app

    vault, second, sessions, app = asyncio.run(scenario())

    assert all(fake.sessions[s]["archived"] is True for s in sessions)
    assert not vault.path.exists() and not second.path.exists()
    assert out(project, "for-each-ref", "--format=%(refname:short)", "refs/heads/omnimaestro/") == ""
    assert out(project, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not app.state.registry.gits[PROJECT].plan_worktree(1).exists()
    assert app.state.registry.index.plans() == [] and app.state.registry.index.cards() == []
    rejected = [e for e in app.state.published if e.kind == "plan_rejected" and e.plan == 1]
    assert rejected[0].data["sessions"][:2] == sessions[:2]  # then the CARD-01 generator, once dispatched (Phase 9)
    assert all(fake.sessions[s]["archived"] is True for s in rejected[0].data["sessions"])


@pytest.mark.edge
def test_an_interrupted_reject_is_finished_at_startup(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app:
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            (vault.path / "REJECTING").write_text("")  # stopped right after the intent was written
            return vault, specifier

    async def second_run():
        async with running(project.parent, fake) as app:
            await until(lambda: "plan_rejected" in kinds(app))

    vault, specifier = asyncio.run(first_run())
    asyncio.run(second_run())
    assert not vault.path.exists() and fake.sessions[specifier]["archived"] is True
    assert out(project, "for-each-ref", "--format=%(refname:short)", "refs/heads/omnimaestro/") == ""


# --- Agent questions ------------------------------------------------------------------


def test_a_question_becomes_attention_question_with_an_email_and_the_held_answer_reaches_the_session(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            fake.sessions[specifier]["pending_elicitations"].append(QUESTION)

            await until(lambda: vault.read_spec().attention == "question")
            spec = vault.read_spec()
            assert spec.question == {"session_id": specifier, **QUESTION}
            assert app.state.registry.index.plans()[0]["spec_attention"] == "question"
            await until(lambda: len(smtp_sink.messages) == 1)
            email = smtp_sink.messages[0]
            assert email["Subject"] == f"[Omnimaestro] {PROJECT} PLAN-001 SPEC: the agent has a question"
            assert all(text in email.get_content() for text in ("Qual catálogo usar?", "- main: Catálogo padrão", "Which checks?", "- Schema"))
            assert engine.active_sessions() == 0  # a pending question frees the slot

            with pytest.raises(EngineError, match="Answer every question"):
                await engine.answer(PROJECT, 1, "SPEC", {"Qual catálogo usar?": "main"})
            await engine.answer(PROJECT, 1, "SPEC", ANSWER)
            assert vault.read_spec().attention == "none"  # recorded at once: the highlight goes
            await until(lambda: not vault.read_spec().held_answers)
            [resolve] = fake.calls("POST", f"/v1/sessions/{specifier}/elicitations/{QUESTION['elicitation_id']}/resolve")
            assert resolve.json == {"action": "accept", "content": ANSWER}
            spec = vault.read_spec()
            assert (spec.attention, spec.question) == ("none", None)
            assert engine.active_sessions() == 1
            await asyncio.sleep(0.3)  # read again and again: the question is not asked twice
            assert vault.read_spec().attention == "none" and len(smtp_sink.messages) == 1
            with pytest.raises(EngineError, match="no pending question"):
                await engine.answer(PROJECT, 1, "SPEC", ANSWER)
            assert kinds(app)[-3:] == ["question_asked", "question_answered", "answer_delivered"]

    asyncio.run(scenario())


def test_a_held_answer_waits_for_a_slot_and_an_expired_question_gets_the_answer_as_a_message(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            engine = app.state.engine
            first = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(first, "SPEC")
            fake.sessions[specifier]["pending_elicitations"].append(QUESTION)
            await until(lambda: first.read_spec().attention == "question")
            second = await engine.create_plan(PROJECT, "Second", "Another Plan.")  # takes the slot the question freed
            other = await briefed(second, "SPEC")

            await engine.answer(PROJECT, 1, "SPEC", ANSWER)
            await asyncio.sleep(0.3)
            assert first.read_spec().held_answers and first.read_spec().attention == "none"  # waiting for a slot
            assert not fake.calls("POST", f"/v1/sessions/{specifier}/elicitations/{QUESTION['elicitation_id']}/resolve")
            assert engine.active_sessions() == 1

            fake.expire_elicitation(specifier, QUESTION["elicitation_id"])  # the 24 h wait runs out meanwhile
            await mcp(app, other, "spec_submit", SPEC_BODY)  # the second specifier is done: its slot is free
            await until(lambda: not first.read_spec().held_answers and not first.read_spec().owed)
            assert not fake.calls("POST", f"/v1/sessions/{specifier}/elicitations/{QUESTION['elicitation_id']}/resolve")
            delivered = messages(fake, specifier)[-1]
            assert "Qual catálogo usar?" in delivered and "Outro: o catálogo `ops`" in delivered and "Row count, Schema" in delivered
            assert [e.data for e in app.state.published if e.kind == "answer_delivered"] == [{"elicitation_id": QUESTION["elicitation_id"], "as_message": True}]

    asyncio.run(scenario())


# --- MCP ----------------------------------------------------------------------------------


def test_an_invalid_plan_submit_returns_the_errors_and_an_identical_spec_submit_sends_one_email(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            for _ in range(3):
                assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
            await settled(vault, "SPEC")
            await asyncio.sleep(0.2)
            assert len(smtp_sink.messages) == 1 and kinds(app).count("spec_submitted") == 1

            await engine.approve(PROJECT, 1, "SPEC")
            planner = await briefed(vault, "PLAN")
            before = vault.plan_path.read_bytes()
            invalid = await mcp(app, planner, "plan_submit", "# PLAN\n\nNo structure at all.\n")
            assert invalid["isError"] is True and invalid["structuredContent"]["errors"]
            assert all(f"- {error}" in invalid["content"][0]["text"] for error in invalid["structuredContent"]["errors"])
            assert vault.plan_path.read_bytes() == before and vault.read_plan().status == "under_development"
            refused = await mcp(app, specifier, "plan_submit", VALID_PLAN)  # not the planner
            assert refused["isError"] is True and vault.plan_path.read_bytes() == before
            assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
            assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
            await settled(vault, "PLAN")
            await asyncio.sleep(0.2)
            assert len(smtp_sink.messages) == 2 and kinds(app).count("plan_submitted") == 1

    asyncio.run(scenario())


# --- Planner without plan_submit ------------------------------------------------------------


def test_a_planner_ending_its_turns_without_plan_submit_is_reprompted_twice_then_blocked_with_an_email(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            await engine.approve(PROJECT, 1, "SPEC")
            planner = await briefed(vault, "PLAN")
            await until(lambda: vault.read_plan().last_message is not None)
            for attempt in (1, 2):
                fake.reply(planner, "I wrote the PLAN in my head.")  # the turn ends, no plan_submit
                await until(lambda: len(messages(fake, planner)) == attempt + 1 and not vault.read_plan().owed)
                assert "without a successful plan_submit" in messages(fake, planner)[-1]
                assert vault.read_plan().reprompts == attempt and vault.read_plan().attention == "none"
            fake.reply(planner, "Still nothing.")
            await until(lambda: vault.read_plan().attention == "blocked")
            plan = vault.read_plan()
            assert "3 turns without a valid plan_submit" in plan.blocked_reason
            await until(lambda: len(smtp_sink.messages) == 2)
            assert smtp_sink.messages[-1]["Subject"] == f"[Omnimaestro] {PROJECT} PLAN-001 PLAN blocked"
            assert plan.blocked_reason in smtp_sink.messages[-1].get_content()
            await asyncio.sleep(0.3)
            assert len(messages(fake, planner)) == 3 and engine.active_sessions() == 0  # blocked: no slot, no more re-prompts

            await engine.regenerate(PROJECT, 1, "PLAN", "Use plan_submit, please.")  # resumes the planner
            assert (vault.read_plan().attention, vault.read_plan().blocked_reason) == ("none", None)
            await until(lambda: messages(fake, planner)[-1] == "Use plan_submit, please.")
            assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
            assert [e.data["attempt"] for e in app.state.published if e.kind == "planner_reprompted"] == [1, 2]

    asyncio.run(scenario())


# --- Emails -------------------------------------------------------------------------------


class Switch:
    """A notification channel that fails while `down`, else hands the email to the real SMTP channel."""

    def __init__(self, channel):
        self.channel, self.down, self.attempts = channel, True, 0

    def send(self, notification) -> None:
        self.attempts += 1
        if self.down:
            raise ConnectionRefusedError("SMTP is down")
        self.channel.send(notification)


@pytest.mark.edge
def test_an_smtp_outage_never_holds_the_commits_nor_the_cards_and_the_email_goes_out_once_it_is_back(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            switch = Switch(app.state.notifier.channels[0])
            app.state.notifier.channels = [switch]
            vault, *_ = await to_plan_review(app)
            await app.state.engine.approve(PROJECT, 1, "PLAN")
            await until(lambda: out(project, "rev-list", "--count", "main..omnimaestro/plan-001") == "2")
            assert [c.column for c in vault.list_cards()] == ["executing", "backlog", "backlog"]  # CARD-01 dispatched (Phase 9)
            await until(lambda: switch.attempts >= 4)
            assert smtp_sink.messages == [] and [e.data["kind"] for e in vault.read_spec().owed + vault.read_plan().owed if e.type == "email"] == ["spec_submitted", "plan_submitted"]
            switch.down = False
            await settled(vault, "SPEC")
            await settled(vault, "PLAN")
            assert sorted(m["Subject"] for m in smtp_sink.messages) == [
                f"[Omnimaestro] {PROJECT} PLAN-001 PLAN submitted for review", f"[Omnimaestro] {PROJECT} PLAN-001 SPEC submitted for review",
            ]

    asyncio.run(scenario())


# --- The authority: one input at a time, gen, effects off the authority -------------------------


def projection(vault) -> tuple:
    """What a SPEC.md says, without the ids and timestamps that differ between two Plans."""
    spec = vault.read_spec()
    return (spec.status, spec.body, spec.attention, spec.gen, [q["elicitation_id"] for q in [spec.question, *spec.queued_questions] if q],
            [a.elicitation_id for a in spec.held_answers], sorted((e.type, e.data.get("kind")) for e in spec.owed))


@pytest.mark.edge
def test_concurrent_inputs_for_one_document_are_applied_one_at_a_time_as_in_series(project, fake, smtp_sink):
    from omnimaestro.core.model import Command, Done, Observation, Observe, SendEmail, ToolCall

    second_question = {"elicitation_id": "elicit_claude_second", "params": {"message": "Allow Bash?", "tool_name": "Bash"}}

    async def scenario():
        # No tick nor hint reads the sessions: the observations are the test's.
        async with running(project.parent, fake, *smtp_args(smtp_sink), tick_interval=1000.0) as app:
            engine = app.state.engine
            engine.hints.reconnect_delay = 1000.0
            app.state.notifier.channels = [Switch(app.state.notifier.channels[0])]  # emails stay owed
            applied, tasks, injected = [], set(), {}

            def on_step(message):
                tasks.add(asyncio.current_task())
                if isinstance(message, Command) and message.name == "answer":
                    applied.append("answer")
                elif isinstance(message, ToolCall):
                    applied.append("spec_submit")
                elif id(message) in injected:
                    applied.append(injected[id(message)])

            engine.on_step = on_step
            plans = []
            for title in ("First", "Second"):
                vault = await engine.create_plan(PROJECT, title, DESCRIPTION)
                specifier = await briefed(vault, "SPEC")
                await mcp(app, specifier, "spec_submit", SPEC_BODY)
                key = (PROJECT, vault.number, "SPEC")
                engine.inbox.put_nowait(Done(Observe(key, vault.read_spec().gen, specifier, None), Observation(False, [QUESTION])))
                await until(lambda: vault.read_spec().attention == "question")
                plans.append((vault, specifier, key))
            applied.clear()

            def inputs(vault, specifier, key):
                spec = vault.read_spec()
                [email] = [e for e in spec.owed if e.type == "email" and e.data["kind"] == "spec_submitted"]
                observed = Done(Observe(key, spec.gen, specifier, None), Observation(False, [QUESTION, second_question]))
                settled_email = Done(SendEmail(key, email.id, None), result="test")
                injected.update({id(observed): "observation", id(settled_email): "email"})
                return {
                    "answer": lambda: engine.answer(PROJECT, vault.number, "SPEC", ANSWER),
                    "spec_submit": lambda: mcp(app, specifier, "spec_submit", SPEC_BODY + "\nRevised.\n"),
                    "observation": lambda: engine.inbox.put_nowait(observed),
                    "email": lambda: engine.inbox.put_nowait(settled_email),
                }

            async def call(action):
                result = action()
                if asyncio.iscoroutine(result):
                    await result

            # PLAN-001: the four inputs at once, from four sources.
            first = inputs(*plans[0])
            await asyncio.gather(*(call(first[name]) for name in ("observation", "answer", "email", "spec_submit")))
            await until(lambda: len(applied) == 4)
            order = list(applied)
            # PLAN-002: the same inputs one after the other, in the order the authority applied them.
            second = inputs(*plans[1])
            for name in order:
                count = len(applied)
                await call(second[name])
                await until(lambda: len(applied) == count + 1)
            assert len(tasks) == 1  # one authority task applied everything
            return [vault for vault, _, _ in plans], order

    (concurrent, serial), order = asyncio.run(scenario())
    assert sorted(order) == ["answer", "email", "observation", "spec_submit"]
    assert projection(concurrent) == projection(serial)
    spec = concurrent.read_spec()
    assert spec.body == SPEC_BODY + "\nRevised.\n" and QUESTION["elicitation_id"] not in [q["elicitation_id"] for q in [spec.question, *spec.queued_questions] if q]
    assert "spec_submitted" in [e.data.get("kind") for e in spec.owed]  # the revised SPEC's own email, the first one settled


@pytest.mark.edge
def test_an_effect_result_for_an_older_gen_is_discarded_without_touching_the_files(project, fake):
    from omnimaestro.core.model import Done, Observation, Observe, StartSession

    async def scenario():
        async with running(project.parent, fake, tick_interval=1000.0) as app:
            engine = app.state.engine
            engine.hints.reconnect_delay = 1000.0
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            await asyncio.sleep(0.2)
            key, gen = (PROJECT, 1, "SPEC"), vault.read_spec().gen
            before = vault.spec_path.read_bytes()
            seen = []
            engine.on_step = lambda message: seen.append(message)
            stale = [
                Done(Observe(key, gen - 1, specifier, None), Observation(False, [QUESTION])),
                Done(StartSession(key, gen - 1, SPECIFIER, vault.path, "late"), result="late-session"),
            ]
            for message in stale:
                engine.inbox.put_nowait(message)
            await until(lambda: all(message in seen for message in stale))
            await until(lambda: fake.calls("PATCH", "/v1/sessions/late-session"))  # the late session is archived
            assert vault.spec_path.read_bytes() == before
            assert vault.read_spec().attention == "none" and vault.read_spec().session_id == specifier

    asyncio.run(scenario())


class SlowChannel:
    def send(self, notification) -> None:
        time.sleep(4)


@pytest.mark.edge
def test_a_blocked_effect_never_delays_an_mcp_call_nor_a_user_action_of_another_plan(project, fake, smtp_sink):
    from omnimaestro.core.model import SendEmail, SendMessage

    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            engine = app.state.engine
            first = await engine.create_plan(PROJECT, "First", DESCRIPTION)
            second = await engine.create_plan(PROJECT, "Second", DESCRIPTION)
            specifiers = [await briefed(first, "SPEC"), await briefed(second, "SPEC")]
            send = engine.client.send_outgoing

            async def stuck(out):
                if out.session_id == specifiers[0]:
                    await asyncio.sleep(4)  # Omnigent hangs on this session
                return await send(out)

            engine.client.send_outgoing = stuck
            app.state.notifier.channels = [SlowChannel()]  # and SMTP hangs
            await mcp(app, specifiers[0], "spec_submit", SPEC_BODY)  # its email hangs
            await engine.regenerate(PROJECT, 1, "SPEC", "More detail.")  # its message hangs
            def hanging() -> bool:
                effects = engine.inflight.values()
                return any(isinstance(e, SendEmail) for e in effects) and any(isinstance(e, SendMessage) and e.out.session_id == specifiers[0] for e in effects)

            await until(hanging)
            await asyncio.sleep(0.2)

            started = time.monotonic()
            assert (await mcp(app, specifiers[1], "spec_submit", SPEC_BODY))["isError"] is False
            mcp_latency = time.monotonic() - started
            started = time.monotonic()
            await engine.approve(PROJECT, 2, "SPEC")
            action_latency = time.monotonic() - started
            assert hanging() and {e.type for e in first.read_spec().owed} == {"email", "message"}  # the first Plan's effects still hang
            return mcp_latency, action_latency

    mcp_latency, action_latency = asyncio.run(scenario())
    assert mcp_latency < 1.0 and action_latency < 1.0, (mcp_latency, action_latency)


# --- Sessions: chat, the agent-slot limit, restarts, lost sessions --------------------------------


def test_chat_goes_to_the_current_session_of_the_card(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault, specifier, planner = await to_plan_review(app)
            await engine.approve(PROJECT, 1, "PLAN")
            with pytest.raises(EngineError, match="no agent session"):
                await engine.chat(PROJECT, 1, "CARD-02", "hello")
            fake.sessions.update({sid: {"id": sid, "items": [], "harness": "other"} for sid in ("gen-1", "eval-1", "eval-2")})
            vault.update_card("CARD-01", lambda card: setattr(card, "generator_session_id", "gen-1"))
            vault.update_card("CARD-02", lambda card: [setattr(card, "column", "reviewing"), setattr(card, "generator_session_id", "gen-2"),
                                                      setattr(card, "evaluator_session_ids", ["eval-1", "eval-2"])])
            sent = [await engine.chat(PROJECT, 1, card, f"to {card}") for card in ("SPEC", "PLAN", "CARD-01", "CARD-02")]
            assert sent == [specifier, planner, "gen-1", "eval-2"]
            assert messages(fake, specifier)[-1] == "to SPEC" and messages(fake, planner)[-1] == "to PLAN"
            with pytest.raises(EngineError, match="Empty"):
                await engine.chat(PROJECT, 1, "SPEC", "  ")

    asyncio.run(scenario())


def test_every_new_document_session_waits_for_a_free_agent_slot_oldest_plan_first(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--max-concurrent-agents", "1") as app:
            engine = app.state.engine
            first = await engine.create_plan(PROJECT, "First", DESCRIPTION)
            specifier = await briefed(first, "SPEC")
            second = await engine.create_plan(PROJECT, "Second", DESCRIPTION)
            third = await engine.create_plan(PROJECT, "Third", DESCRIPTION)
            await asyncio.sleep(0.3)
            assert second.read_spec().session_id is None and third.read_spec().session_id is None  # waiting for the slot
            assert len(fake.calls("POST", "/v1/sessions")) == 1 and engine.active_sessions() == 1

            await mcp(app, specifier, "spec_submit", SPEC_BODY)  # the first specifier is done: its slot goes to the oldest waiting Plan
            other = await briefed(second, "SPEC")
            await asyncio.sleep(0.3)
            assert third.read_spec().session_id is None
            await engine.approve(PROJECT, 1, "SPEC")  # the planner waits as well
            await asyncio.sleep(0.3)
            assert first.read_plan().session_id is None and first.read_plan().status == "under_development"
            await mcp(app, other, "spec_submit", SPEC_BODY)
            await briefed(first, "PLAN")  # PLAN-001 is older than PLAN-003
            assert third.read_spec().session_id is None and engine.active_sessions() == 1
            assert len(fake.calls("POST", "/v1/sessions")) == 3

    asyncio.run(scenario())


@pytest.mark.edge
def test_a_restart_starts_a_missing_specifier_and_delivers_an_owed_first_message_once(project, fake):
    from omnimaestro.omnigent import OmnigentError

    async def first_run():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            fake.script("POST", "/v1/sessions", 503, {"error": {"code": "unavailable", "message": "down"}})
            first = await engine.create_plan(PROJECT, "First", DESCRIPTION)  # Omnigent cannot create sessions
            await until(lambda: len(fake.calls("POST", "/v1/sessions")) >= 2)
            assert first.read_spec().session_id is None
            del fake.overrides[("POST", "/v1/sessions")]

            async def down(*args, **kwargs):
                raise OmnigentError("Omnigent POST events failed: ConnectError")

            engine.client.send_outgoing = engine.client.ensure_message = down  # and then cannot take messages
            await until(lambda: first.read_spec().session_id is not None)
            await asyncio.sleep(0.3)
            assert [e.data["kind"] for e in first.read_spec().owed] == ["brief"]
            return first

    async def restarted():
        async with running(project.parent, fake):
            await briefed(first, "SPEC")
            await asyncio.sleep(0.3)

    first = asyncio.run(first_run())
    asyncio.run(restarted())
    session = first.read_spec().session_id
    assert [item["role"] for item in fake.sessions[session]["items"]] == ["user"]  # delivered once
    assert [s["id"] for s in fake.sessions.values() if s["labels"] == {LABEL_KEY: f"{PROJECT}/PLAN-001/SPEC"}] == [session]


@pytest.mark.edge
def test_a_lost_document_session_is_replaced_and_briefed_again(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            old = await briefed(vault, "SPEC")
            fake.sessions[old]["archived"] = True  # archived in Omnigent behind Omnimaestro's back
            await until(lambda: vault.read_spec().session_id not in (None, old))
            new = await briefed(vault, "SPEC")
            assert messages(fake, new) == messages(fake, old) and "session_gone" in kinds(app)
            assert app.state.engine.active_sessions() == 1

    asyncio.run(scenario())


def test_without_vault_versioning_the_vault_stays_in_the_main_checkout(project, fake):
    async def scenario():
        async with running(project.parent, fake, "--no-vault-versioning") as app:
            vault, *_ = await to_plan_review(app)
            await app.state.engine.approve(PROJECT, 1, "PLAN")
            assert vault.path.parent == project / ".omnimaestro" / "plans"
            assert fake.sessions[vault.read_spec().session_id]["workspace"] == str(app.state.registry.gits[PROJECT].plan_worktree(1).resolve())
            assert not vault.read_plan().owed  # nothing to commit
            assert out(project, "rev-list", "--count", "main..omnimaestro/plan-001") == "0"
            await app.state.engine.reject(PROJECT, 1)
            await until(lambda: "plan_rejected" in kinds(app))
            return vault

    vault = asyncio.run(scenario())
    assert not vault.path.exists()
    assert out(project, "for-each-ref", "--format=%(refname:short)", "refs/heads/omnimaestro/") == ""


APPROVAL = {"elicitation_id": "elicit_claude_approval_1", "params": {"mode": "form", "message": "Allow Bash: rm -rf build?", "tool_name": "Bash"}}


def test_tool_approvals_use_the_same_flow_and_a_question_answered_elsewhere_is_cleared(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            vault = await engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            fake.sessions[specifier]["pending_elicitations"].append(APPROVAL)
            await until(lambda: vault.read_spec().attention == "question")
            await engine.answer(PROJECT, 1, "SPEC", action="decline")
            await until(lambda: fake.calls("POST", f"/v1/sessions/{specifier}/elicitations/{APPROVAL['elicitation_id']}/resolve"))
            [resolve] = fake.calls("POST", f"/v1/sessions/{specifier}/elicitations/{APPROVAL['elicitation_id']}/resolve")
            assert resolve.json == {"action": "decline"}

            second = {"elicitation_id": "elicit_claude_approval_2", "params": APPROVAL["params"]}
            fake.sessions[specifier]["pending_elicitations"].append(second)
            await until(lambda: vault.read_spec().attention == "question")
            fake.sessions[specifier]["pending_elicitations"].clear()  # answered in Omnigent
            await until(lambda: vault.read_spec().attention == "none" and vault.read_spec().question is None)
            assert kinds(app)[-5:] == ["question_asked", "question_answered", "answer_delivered", "question_asked", "question_resolved"]

    asyncio.run(scenario())


@pytest.mark.edge
def test_a_restart_reads_the_live_sessions_again_without_asking_twice(project, fake, smtp_sink):
    async def first_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            vault = await app.state.engine.create_plan(PROJECT, TITLE, DESCRIPTION)
            specifier = await briefed(vault, "SPEC")
            fake.sessions[specifier]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_spec().attention == "question" and not vault.read_spec().owed)
            return vault, specifier

    async def second_run():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app:
            await until(lambda: app.state.engine.hints.watching == {specifier})
            await asyncio.sleep(0.3)
            assert vault.read_spec().attention == "question" and "question_asked" not in kinds(app)

    vault, specifier = asyncio.run(first_run())
    asyncio.run(second_run())
    assert len(smtp_sink.messages) == 1 and len(messages(fake, specifier)) == 1


SLOW_GIT = """#!/bin/sh
# `git worktree add` of PLAN-003 takes 4 s (e.g. a large checkout); every other git call is the real one.
case "$*" in
  *"worktree add"*plan-003*) touch "{marker}"; sleep 4 ;;
esac
exec "{git}" "$@"
"""


@pytest.mark.edge
def test_slow_git_work_never_blocks_the_authority_behind_an_owed_commit(project, fake, tmp_path, monkeypatch):
    import os
    import shutil

    bin_dir, marker = tmp_path / "slow-git", tmp_path / "slow-git-started"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(SLOW_GIT.format(marker=marker, git=shutil.which("git")))
    (bin_dir / "git").chmod(0o755)

    async def scenario():
        async with running(project.parent, fake) as app:
            engine = app.state.engine
            third = await engine.create_plan(PROJECT, "Third", DESCRIPTION)  # PLAN-001: answers while git is slow
            second = await engine.create_plan(PROJECT, "Second", DESCRIPTION)  # PLAN-002: its approval commit is owed
            specifiers = [await briefed(third, "SPEC"), await briefed(second, "SPEC")]
            await mcp(app, specifiers[1], "spec_submit", SPEC_BODY)
            monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
            creating = asyncio.create_task(engine.create_plan(PROJECT, "Slow", DESCRIPTION))  # PLAN-003: git holds its lock for 4 s
            await until(marker.exists)
            await engine.approve(PROJECT, 2, "SPEC")
            await until(lambda: any(e.startswith("commit-") for e in engine.inflight))
            # The loop itself must stay free: a frozen authority write would freeze this sleep and the MCP call.
            started = time.monotonic()
            await asyncio.sleep(0.1)
            assert (await mcp(app, specifiers[0], "spec_submit", SPEC_BODY))["isError"] is False
            mcp_latency = time.monotonic() - started
            started = time.monotonic()
            await engine.regenerate(PROJECT, 1, "SPEC", "More detail.")
            action_latency = time.monotonic() - started
            await creating
            await until(lambda: out(project, "rev-list", "--count", "main..omnimaestro/plan-002") == "1")
            return mcp_latency, action_latency

    mcp_latency, action_latency = asyncio.run(scenario())
    assert mcp_latency < 1.0 and action_latency < 1.0, (mcp_latency, action_latency)
