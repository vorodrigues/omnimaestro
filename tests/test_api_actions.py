"""The user actions of the UI API against the reconciliation engine and the fake Omnigent: each has the effect of the
engine test it mirrors (tests/test_core.py) and returns before anything reaches an agent."""

import asyncio
import subprocess
from contextlib import asynccontextmanager

import httpx2
import pytest

from omnimaestro.core.model import DeliverAnswer, PrepareMessage, SendMessage, StartSession
from omnimaestro.vault import LogEntry
from plan_samples import VALID_PLAN
from test_core import (  # noqa: F401 (fixtures)
    ANSWER, DESCRIPTION, PROJECT, QUESTION, SPEC_BODY, TITLE, briefed, fake, kinds, mcp, messages, out, project, running, settled, smtp_args, until,
)

AGENT_EFFECTS = (StartSession, PrepareMessage, SendMessage, DeliverAnswer)
NEEDS_PHASE_9 = pytest.mark.skip(reason="needs Phase 9")


def card(name: str, number: int = 1, project: str = PROJECT) -> str:
    return f"/api/projects/{project}/plans/{number}/cards/{name}"


@asynccontextmanager
async def api(app):
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1") as http:
        yield http


def gate_agents(engine) -> asyncio.Event:
    """Hold every effect that reaches an agent (session start, message, answer) until the gate is set."""
    gate, run = asyncio.Event(), engine.executors.run

    async def gated(effect):
        if isinstance(effect, AGENT_EFFECTS):
            await gate.wait()
        return await run(effect)

    engine.executors.run = gated
    return gate


async def item(http, name: str, number: int = 1) -> dict:
    response = await http.get(card(name, number))
    assert response.status_code == 200, response.text
    return response.json()


async def to_spec_review(app, http, gate):
    """Create a Plan through the API and have its specifier submit the SPEC; returns (vault, specifier)."""
    assert (await http.post(f"/api/projects/{PROJECT}/plans", json={"title": TITLE, "description": DESCRIPTION})).status_code == 201
    gate.set()
    vault = app.state.registry.plan_vault(PROJECT, 1)
    specifier = await briefed(vault, "SPEC")
    assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
    return vault, specifier


def test_create_plan_and_both_approvals_have_the_engine_effects_and_return_before_any_agent_is_reached(project, fake, smtp_sink):
    async def scenario():
        async with running(project.parent, fake, *smtp_args(smtp_sink)) as app, api(app) as http:
            gate = gate_agents(app.state.engine)
            created = await http.post(f"/api/projects/{PROJECT}/plans", json={"title": TITLE, "description": DESCRIPTION})
            assert created.status_code == 201, created.text
            plan = created.json()
            assert (plan["id"], plan["title"], plan["description"], plan["stage"]) == ("PLAN-001", TITLE, DESCRIPTION, "specification")
            assert [(i["id"], i["status"], i["session_id"]) for i in plan["items"]] == [("SPEC", "under_development", None)]
            await asyncio.sleep(0.3)
            assert not fake.calls("POST", "/v1/sessions")  # returned before the specifier session exists
            gate.set()
            vault = app.state.registry.plan_vault(PROJECT, 1)
            specifier = await briefed(vault, "SPEC")
            assert (await mcp(app, specifier, "spec_submit", SPEC_BODY))["isError"] is False
            spec = await item(http, "SPEC")
            assert (spec["status"], spec["highlight"], spec["body"], spec["session_id"]) == ("under_review", True, SPEC_BODY, specifier)

            gate.clear()
            approved = await http.post(card("SPEC") + "/approve", json={"expected_updated_at": spec["updated_at"]})
            assert approved.status_code == 200, approved.text
            assert (approved.json()["status"], approved.json()["highlight"]) == ("approved", False)
            await asyncio.sleep(0.3)
            assert len(fake.calls("POST", "/v1/sessions")) == 1  # returned before the planner session exists
            gate.set()
            planner = await briefed(vault, "PLAN")
            assert (await mcp(app, planner, "plan_submit", VALID_PLAN))["isError"] is False
            plan_item = await item(http, "PLAN")
            assert (plan_item["status"], plan_item["highlight"]) == ("under_review", True)
            approved = await http.post(card("PLAN") + "/approve", json={"expected_updated_at": plan_item["updated_at"], "edits": ""})
            assert approved.status_code == 200 and approved.json()["status"] == "approved"
            board = (await http.get("/api/board")).json()
            [row] = board["projects"][0]["plans"]
            assert [(i["id"], i["column"]) for i in row["items"]] == [
                ("SPEC", "specification"), ("PLAN", "planning"), ("CARD-01", "backlog"), ("CARD-02", "backlog"), ("CARD-03", "backlog"),
            ]
            await settled(vault, "SPEC")
            await settled(vault, "PLAN")
            assert kinds(app) == [
                "plan_created", "session_started", "spec_submitted", "spec_approved", "session_started", "plan_submitted", "plan_approved",
            ]

    asyncio.run(scenario())
    assert out(project, "log", "--format=%s", "main..omnimaestro/plan-001").splitlines() == ["PLAN-001: PLAN approved", "PLAN-001: SPEC approved"]
    assert [m["Subject"] for m in smtp_sink.messages] == [
        f"[Omnimaestro] {PROJECT} PLAN-001 SPEC submitted for review", f"[Omnimaestro] {PROJECT} PLAN-001 PLAN submitted for review",
    ]


def test_regenerate_and_approve_need_the_version_seen_and_store_the_edits(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            gate = gate_agents(app.state.engine)
            vault, specifier = await to_spec_review(app, http, gate)
            seen = (await item(http, "SPEC"))["updated_at"]
            await mcp(app, specifier, "spec_submit", SPEC_BODY + "\nA newer version.\n")  # submitted again after the user opened it
            before = vault.spec_path.read_bytes()
            for action, body in (("approve", {}), ("regenerate", {"instructions": "More detail."})):
                refused = await http.post(card("SPEC") + f"/{action}", json={"expected_updated_at": seen, **body})
                assert refused.status_code == 409 and "changed since it was opened" in refused.json()["detail"]
                assert (await http.post(card("SPEC") + f"/{action}", json=body)).status_code == 422  # the version is required
            assert vault.spec_path.read_bytes() == before

            current = (await item(http, "SPEC"))["updated_at"]
            posts = len(fake.calls("POST"))
            for missing in ("", "  \n"):
                refused = await http.post(card("SPEC") + "/regenerate", json={"expected_updated_at": current, "instructions": missing, "edits": "# x"})
                assert refused.status_code == 409 and "needs instructions" in refused.json()["detail"]
            assert len(fake.calls("POST")) == posts and vault.spec_path.read_bytes() == before

            gate.clear()
            instructions = "  Add a section on retries.\nKeep it short.  "
            regenerated = await http.post(card("SPEC") + "/regenerate", json={
                "expected_updated_at": current, "instructions": instructions, "edits": "# SPEC edited by the user\n"})
            assert regenerated.status_code == 200, regenerated.text
            assert (regenerated.json()["status"], regenerated.json()["body"]) == ("under_development", "# SPEC edited by the user\n")
            await asyncio.sleep(0.3)
            assert instructions not in messages(fake, specifier)  # returned before the delivery
            gate.set()
            await settled(vault, "SPEC")
            assert messages(fake, specifier)[-1] == instructions

            await mcp(app, specifier, "spec_submit", SPEC_BODY)
            edits = SPEC_BODY + "\n## Edited by the user\n"
            approved = await http.post(card("SPEC") + "/approve", json={"expected_updated_at": (await item(http, "SPEC"))["updated_at"], "edits": edits})
            assert approved.status_code == 200 and approved.json()["body"] == edits == vault.read_spec().body
            planner = await briefed(vault, "PLAN")
            await mcp(app, planner, "plan_submit", VALID_PLAN)
            invalid = await http.post(card("PLAN") + "/approve", json={"expected_updated_at": (await item(http, "PLAN"))["updated_at"], "edits": "# PLAN without structure\n"})
            assert invalid.status_code == 422 and "not decomposable" in invalid.json()["detail"]
            assert vault.read_plan().status == "under_review" and vault.list_cards() == []
            again = await http.post(card("SPEC") + "/approve", json={"expected_updated_at": vault.read_spec().updated_at})
            assert again.status_code == 409  # already approved

    asyncio.run(scenario())


def test_reject_takes_the_plan_off_the_board_at_once_and_removes_it(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            gate = gate_agents(app.state.engine)
            vault, specifier = await to_spec_review(app, http, gate)
            rejected = await http.post(f"/api/projects/{PROJECT}/plans/1/reject")
            assert rejected.status_code == 202 and rejected.json() == {"project": PROJECT, "number": 1, "rejecting": True}
            board = (await http.get("/api/board", params={"active_projects": False, "active_plans": False})).json()
            assert board["projects"] == [{"name": PROJECT, "active": False, "plans": []}]
            assert (await http.get(card("SPEC"))).status_code == 404
            await until(lambda: "plan_rejected" in kinds(app))
            assert "plan_rejecting" in kinds(app)
            await until(lambda: fake.sessions[specifier]["archived"] is True)
            return vault

    vault = asyncio.run(scenario())
    assert not vault.path.exists()
    assert out(project, "for-each-ref", "--format=%(refname:short)", "refs/heads/omnimaestro/") == ""


def test_an_answer_is_recorded_at_once_shown_as_waiting_for_a_slot_and_then_delivered(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            gate = gate_agents(app.state.engine)
            assert (await http.post(f"/api/projects/{PROJECT}/plans", json={"title": TITLE, "description": DESCRIPTION})).status_code == 201
            gate.set()
            vault = app.state.registry.plan_vault(PROJECT, 1)
            specifier = await briefed(vault, "SPEC")
            fake.sessions[specifier]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_spec().attention == "question")
            spec = await item(http, "SPEC")
            assert (spec["attention"], spec["highlight"], spec["questions"]) == ("question", True, [{"session_id": specifier, **QUESTION}])

            partial = await http.post(card("SPEC") + "/answer", json={"content": {"Qual catálogo usar?": "main"}})
            assert partial.status_code == 409 and "Answer every question" in partial.json()["detail"]
            gate.clear()
            answered = await http.post(card("SPEC") + "/answer", json={"content": ANSWER, "elicitation_id": QUESTION["elicitation_id"]})
            assert answered.status_code == 200, answered.text
            view = answered.json()
            assert (view["attention"], view["highlight"], view["questions"], view["awaiting_slot"]) == ("none", False, [], True)
            await asyncio.sleep(0.3)
            resolve = f"/v1/sessions/{specifier}/elicitations/{QUESTION['elicitation_id']}/resolve"
            assert not fake.calls("POST", resolve)  # returned before the delivery
            assert (await item(http, "SPEC"))["awaiting_slot"] is True
            gate.set()
            await until(lambda: not vault.read_spec().held_answers)
            assert [r.json for r in fake.calls("POST", resolve)] == [{"action": "accept", "content": ANSWER}]
            assert (await item(http, "SPEC"))["awaiting_slot"] is False
            again = await http.post(card("SPEC") + "/answer", json={"content": ANSWER})
            assert again.status_code == 409 and "no pending question" in again.json()["detail"]
            assert kinds(app)[-3:] == ["question_asked", "question_answered", "answer_delivered"]

    asyncio.run(scenario())


def test_chat_goes_to_the_current_session_of_each_card_and_returns_before_the_agent_takes_it(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            gate = gate_agents(app.state.engine)
            vault, specifier = await to_spec_review(app, http, gate)
            fake.hold_inputs.add(specifier)  # the agent's TUI has not taken its queued inputs
            sent = await http.post(card("SPEC") + "/chat", json={"text": "hello specifier"})
            assert sent.status_code == 202 and sent.json() == {"session_id": specifier}
            assert [i["content"][0]["text"] for i in fake.snapshot_inputs(specifier)] == ["hello specifier"]  # queued, not taken
            fake.consume(specifier)
            assert (await http.post(card("SPEC") + "/chat", json={"text": "  "})).status_code == 409

            await http.post(card("SPEC") + "/approve", json={"expected_updated_at": vault.read_spec().updated_at})
            planner = await briefed(vault, "PLAN")
            await mcp(app, planner, "plan_submit", VALID_PLAN)
            await http.post(card("PLAN") + "/approve", json={"expected_updated_at": vault.read_plan().updated_at})
            assert (await http.post(card("CARD-02") + "/chat", json={"text": "hi"})).status_code == 409  # no session yet
            assert (await http.post(card("CARD-09") + "/chat", json={"text": "hi"})).status_code == 404
            fake.sessions.update({sid: {"id": sid, "items": [], "harness": "other"} for sid in ("gen-2", "eval-1")})
            vault.update_card("CARD-02", lambda c: [setattr(c, "column", "reviewing"), setattr(c, "generator_session_id", "gen-2"),
                                                    setattr(c, "evaluator_session_ids", ["eval-1"])])
            sent = await http.post(card("CARD-02") + "/chat", json={"text": "to the evaluator"})
            assert sent.json() == {"session_id": "eval-1"} and messages(fake, "eval-1") == ["to the evaluator"]
            assert (await http.post(card("PLAN") + "/chat", json={"text": "to the planner"})).json() == {"session_id": planner}

    asyncio.run(scenario())


def test_a_project_is_created_or_cloned_and_never_without_a_remote(project, fake, tmp_path):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            root = project.parent
            subprocess.run(["git", "init", "--bare", "-q", str(tmp_path / "new.git")], check=True)
            missing = await http.post("/api/projects", json={"name": "orphan", "remote": " ", "mode": "create"})
            assert missing.status_code == 400 and "remote" in missing.json()["detail"]
            assert not (root / "orphan").exists()

            created = await http.post("/api/projects", json={"name": "fresh", "remote": str(tmp_path / "new.git"), "mode": "create"})
            assert created.status_code == 201 and created.json() == {"name": "fresh"}
            cloned = await http.post("/api/projects", json={"name": "copy", "remote": str(tmp_path / "new.git"), "mode": "clone"})
            assert cloned.status_code == 201
            assert (await http.post("/api/projects", json={"name": "fresh", "remote": str(tmp_path / "new.git")})).status_code == 409
            assert [p["name"] for p in (await http.get("/api/projects")).json()] == [PROJECT, "fresh", "copy"]
            for name in ("fresh", "copy"):
                assert (root / name / ".omnimaestro" / "plans").is_dir()
                assert out(root / name, "remote", "get-url", "origin") == str(tmp_path / "new.git")
            board = (await http.get("/api/board", params={"active_projects": False})).json()
            assert [p["name"] for p in board["projects"]] == ["copy", "fresh", PROJECT]
            assert [e.kind for e in app.state.published] == ["project_created", "project_created"]

            plan = await http.post("/api/projects/fresh/plans", json={"title": "First", "description": "In the new Project."})
            assert plan.status_code == 201, plan.text
            vault = app.state.registry.plan_vault("fresh", 1)
            specifier = await briefed(vault, "SPEC")
            assert [p["name"] for p in fake.projects if p["id"] == fake.sessions[specifier]["project_id"]] == ["fresh"]

    asyncio.run(scenario())


@NEEDS_PHASE_9
def test_retry_resets_the_iterations_and_returns_a_blocked_card_to_executing(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            gate = gate_agents(app.state.engine)
            vault, specifier = await to_spec_review(app, http, gate)
            await http.post(card("SPEC") + "/approve", json={"expected_updated_at": vault.read_spec().updated_at})
            planner = await briefed(vault, "PLAN")
            await mcp(app, planner, "plan_submit", VALID_PLAN)
            await http.post(card("PLAN") + "/approve", json={"expected_updated_at": vault.read_plan().updated_at})
            await until(lambda: vault.read_card("CARD-01").generator_session_id is not None)
            vault.update_card("CARD-01", lambda c: [setattr(c, "attention", "blocked"), setattr(c, "iteration", 3),
                                                    c.log.append(LogEntry(3, "blocked", "3 iterations without approval"))])
            blocked = await item(http, "CARD-01")
            assert (blocked["highlight"], blocked["blocked_reason"]) == (True, "3 iterations without approval")
            gate.clear()
            retried = await http.post(card("CARD-01") + "/retry", json={})
            assert retried.status_code == 200, retried.text
            assert (retried.json()["iteration"], retried.json()["attention"], retried.json()["highlight"]) == (0, "none", False)
            gate.set()
            await until(lambda: vault.read_card("CARD-01").column == "executing")
            assert (await http.post(card("CARD-01") + "/retry", json={})).status_code == 409  # not blocked any more

    asyncio.run(scenario())


@NEEDS_PHASE_9
def test_an_answer_to_a_card_question_is_held_then_delivered_to_its_generator(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            gate = gate_agents(app.state.engine)
            vault, specifier = await to_spec_review(app, http, gate)
            await http.post(card("SPEC") + "/approve", json={"expected_updated_at": vault.read_spec().updated_at})
            planner = await briefed(vault, "PLAN")
            await mcp(app, planner, "plan_submit", VALID_PLAN)
            await http.post(card("PLAN") + "/approve", json={"expected_updated_at": vault.read_plan().updated_at})
            await until(lambda: vault.read_card("CARD-01").generator_session_id is not None)
            generator = vault.read_card("CARD-01").generator_session_id
            fake.sessions[generator]["pending_elicitations"].append(QUESTION)
            await until(lambda: vault.read_card("CARD-01").attention == "question")
            gate.clear()
            answered = await http.post(card("CARD-01") + "/answer", json={"content": ANSWER})
            assert answered.status_code == 200, answered.text
            assert (answered.json()["attention"], answered.json()["highlight"]) == ("none", False)
            resolve = f"/v1/sessions/{generator}/elicitations/{QUESTION['elicitation_id']}/resolve"
            assert not fake.calls("POST", resolve)
            gate.set()
            await until(lambda: fake.calls("POST", resolve))
            assert fake.calls("POST", resolve)[0].json == {"action": "accept", "content": ANSWER}

    asyncio.run(scenario())
