"""`Propose fix` and the `Reject` of a revision through the API (SPEC-3 "Criação por `Propose fix`", "`Reject` de uma
revision"), against the fake Omnigent and a simulated GitHub (tests/test_gitops.py FakePullRequests); `origin` is a
local bare repo."""

import asyncio

from test_api_actions import api
from test_core import PROJECT, briefed, fake, mcp, messages, out, project, running, until  # noqa: F401 (fixtures)
from test_core_merge import MERGE, plan_row, published, remote_head
from test_core_revisions import INSTRUCTIONS, REVISION_PLAN, REVISION_SPEC
from test_gitops import refuse_with_a_failed_check

PLAN_URL = f"/api/projects/{PROJECT}/plans/1"


async def refused(app, fake, http):
    """PLAN-001 published, then its Merge refused by a failed check; returns (vault, the refusal's feedback)."""
    vault = await published(app, fake)
    refuse_with_a_failed_check(app.state.prs)
    return vault, (await http.post(MERGE)).json()["refusal"]["feedback"]


def test_the_first_message_of_the_revision_specifier_carries_the_feedback_and_instructions_sent_by_propose_fix(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault, feedback = await refused(app, fake, http)
            assert (await plan_row(http))["propose_fix"] is True
            edited = feedback + "\nAlso keep the loader."
            response = await http.post(f"{PLAN_URL}/propose-fix", json={"feedback": edited, "instructions": INSTRUCTIONS})
            assert (response.status_code, response.json()) == (201, {"project": PROJECT, "number": 1, "revision": 2})
            row = await plan_row(http)
            assert (row["stage"], row["revision"], row["propose_fix"]) == ("specification", 2, False)
            first = messages(fake, await briefed(vault, "SPEC"))[0]
            assert edited in first and INSTRUCTIONS in first

    asyncio.run(scenario())


def test_rejecting_a_revision_in_planning_removes_only_its_documents_commits_the_removal_and_archives_its_sessions(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault, feedback = await refused(app, fake, http)
            first = {p.name: p.read_bytes() for p in vault.path.rglob("*.md") if p.name != "PLAN.md"}
            refusal = (await plan_row(http))["pr_refusal"]
            assert (await http.post(f"{PLAN_URL}/propose-fix", json={"feedback": feedback})).status_code == 201
            specifier = await briefed(vault, "SPEC")
            assert (await mcp(app, specifier, "spec_submit", REVISION_SPEC))["isError"] is False
            await app.state.engine.approve(PROJECT, 1, "SPEC")
            planner = await briefed(vault, "PLAN")
            assert (await mcp(app, planner, "plan_submit", REVISION_PLAN))["isError"] is False
            assert (await plan_row(http))["stage"] == "planning"

            response = await http.post(f"{PLAN_URL}/reject", json={"revision": 2})
            assert (response.status_code, response.json()) == (202, {"project": PROJECT, "number": 1, "rejecting": False, "revision": 2})
            assert vault.revisions() == [1] and not (vault.path / "SPEC-r2.md").exists() and not (vault.path / "PLAN-r2.md").exists()
            assert {p.name: p.read_bytes() for p in vault.path.rglob("*.md") if p.name != "PLAN.md"} == first  # only its documents removed
            await until(lambda: fake.sessions[specifier]["archived"] and fake.sessions[planner]["archived"])
            await until(lambda: not vault.read_plan().owed and remote_head(project) == out(project, "rev-parse", "omnimaestro/plan-001"))
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            assert out(worktree, "log", "-1", "--format=%s") == "PLAN-001: revision rejected"
            assert "SPEC-r2.md" not in out(worktree, "ls-tree", "-r", "--name-only", "HEAD")
            row = await plan_row(http)
            assert (row["stage"], row["revision"], row["pr_state"], row["merge_blocked"], row["propose_fix"]) == ("execution", 1, "refused", None, True)
            assert row["pr_refusal"] == refusal and row["revise"] is True  # the previous record's state, as it was
            assert [(i["id"], i["column"]) for i in row["items"] if i["kind"] == "card"] == [("CARD-01", "done")]
            assert (await http.post(f"{PLAN_URL}/reject", json={"revision": 2})).json()["revision"] == 2 and vault.path.exists()  # repeated: no-op

            # A new revision 2 up to its approved PLAN: its Reject is no longer available.
            assert (await http.post(f"{PLAN_URL}/propose-fix", json={"feedback": feedback})).json()["revision"] == 2
            specifier = await briefed(vault, "SPEC")
            assert (await mcp(app, specifier, "spec_submit", REVISION_SPEC))["isError"] is False
            await app.state.engine.approve(PROJECT, 1, "SPEC")
            planner = await briefed(vault, "PLAN")
            assert (await mcp(app, planner, "plan_submit", REVISION_PLAN))["isError"] is False
            await app.state.engine.approve(PROJECT, 1, "PLAN")
            assert (await http.post(f"{PLAN_URL}/reject", json={"revision": 2})).status_code == 409 and vault.revisions() == [1, 2]

    asyncio.run(scenario())
