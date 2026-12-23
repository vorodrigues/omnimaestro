"""Revisions of a Plan (SPEC-3 "Revisions"): a revision 2 created by the engine after revision 1 is Done and published,
against the fake Omnigent and a simulated GitHub (tests/test_gitops.py FakePullRequests); `origin` is a local bare repo."""

import asyncio

import pytest

from omnimaestro.vault import FrozenFileError
from test_api_actions import api
from test_core import PROJECT, SPEC_BODY, briefed, fake, kinds, mcp, messages, out, project, running, until  # noqa: F401 (fixtures)
from test_core_cards import assigned, finish
from test_core_merge import MERGE, plan_row, published, remote_head

FEEDBACK = "Check `tests` failed: AssertionError in test_a."
INSTRUCTIONS = "Keep the public API unchanged."
REVISION_SPEC = "# SPEC — Fix\n\n## Objetivo\n\nFazer o check `tests` passar.\n"
REVISION_PLAN = """# PLAN — Fix

## Patterns

- Code in EN-US.

## Card DAG

CARD-02 alone.

### CARD-02: Fix the checks

Depends on:

#### Tasks
- [ ] Fix test_a

#### Success Criteria
- [ ] The checks pass

#### References
"""


async def revision_in_planning(app, fake):
    """PLAN-001 published (CARD-01 Done), then revision 2 created by the engine and its SPEC approved; returns
    (vault, first revision's documents as bytes, revision specifier, revision planner)."""
    vault = await published(app, fake)
    first = vault.spec_path.read_bytes(), vault.plan_path.read_bytes()
    assert await app.state.engine.create_revision(PROJECT, 1, FEEDBACK, INSTRUCTIONS) == 2
    assert (vault.revisions(), vault.stage()) == ([1, 2], "specification")
    specifier = await briefed(vault, "SPEC")
    assert (await mcp(app, specifier, "spec_submit", REVISION_SPEC))["isError"] is False
    fake.reply(specifier, "SPEC submitted.")
    await app.state.engine.approve(PROJECT, 1, "SPEC")
    planner = await briefed(vault, "PLAN")
    return vault, first, specifier, planner


def test_a_revision_created_by_the_engine_goes_through_specification_and_planning_with_each_document_editable_only_in_its_stage(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            first = vault.spec_path.read_bytes(), vault.plan_path.read_bytes()
            first_specifier = vault.read_spec(1).session_id
            await app.state.engine.create_revision(PROJECT, 1, FEEDBACK, INSTRUCTIONS)

            # Specification: SPEC-r2 under development, PLAN-r2 not writable yet; Merge refused while the revision runs.
            row = await plan_row(http)
            assert (row["stage"], row["revision"], [r["revision"] for r in row["revisions"]]) == ("specification", 2, [1, 2])
            assert row["merge_blocked"] == "A revision is in progress" and (await http.post(MERGE)).status_code == 409
            with pytest.raises(FrozenFileError):
                vault.write_plan(body=REVISION_PLAN)
            specifier = await briefed(vault, "SPEC")
            assert specifier != first_specifier and vault.spec_path.name == "SPEC-r2.md"
            assert (await mcp(app, first_specifier, "spec_submit", "# Other\n"))["isError"] is True  # revision 1's specifier no longer owns it
            assert (await mcp(app, specifier, "spec_submit", REVISION_SPEC))["isError"] is False
            await app.state.engine.approve(PROJECT, 1, "SPEC")

            # Planning: SPEC-r2 frozen, PLAN-r2 written by its planner.
            assert (await plan_row(http))["stage"] == "planning"
            with pytest.raises(FrozenFileError):
                vault.write_spec(body="# Changed\n")
            planner = await briefed(vault, "PLAN")
            assert (await mcp(app, planner, "plan_submit", REVISION_PLAN))["isError"] is False
            await app.state.engine.approve(PROJECT, 1, "PLAN")

            # Execution: both frozen; revision 1's documents never changed.
            assert (await plan_row(http))["stage"] == "execution" and vault.read_plan().status == "approved"
            with pytest.raises(FrozenFileError):
                vault.write_plan(body=REVISION_PLAN + "\n")
            assert vault.read_spec(2).body == REVISION_SPEC and vault.read_plan(2).body == REVISION_PLAN
            assert (vault.document_path("SPEC", 1).read_bytes(), vault.document_path("PLAN", 1).read_bytes()) == first

    asyncio.run(scenario())


def test_finishing_the_revision_cards_pushes_the_plan_branch_without_opening_a_new_pr(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault, _, _, planner = await revision_in_planning(app, fake)
            assert (await mcp(app, planner, "plan_submit", REVISION_PLAN))["isError"] is False
            await app.state.engine.approve(PROJECT, 1, "PLAN")
            assert vault.read_card("CARD-02").revision == 2
            await assigned(app, vault, "CARD-02")
            await finish(app, fake, vault, "CARD-02")
            await until(lambda: not vault.read_card("CARD-02").owed and remote_head(project) == out(project, "rev-parse", "omnimaestro/plan-001"))
            pushed = out(project, "log", "--format=%s", "omnimaestro/plan-001")
            assert "PLAN-001: CARD-02 done" in pushed and "PLAN-001: SPEC approved" in pushed.split("CARD-01 done")[0]
            assert len(app.state.prs.created) == 1 and kinds(app).count("plan_published") == 1

    asyncio.run(scenario())


def test_the_first_messages_of_the_revision_specifier_and_planner_carry_the_earlier_documents_results_feedback_and_first_card_number(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault, _, specifier, planner = await revision_in_planning(app, fake)
            brief = messages(fake, specifier)[0]
            for expected in (
                '<file path="SPEC.md">', SPEC_BODY.strip(), '<file path="PLAN.md">', "### CARD-01: A",  # the earlier documents
                '<file path="CARD-01-a.md">', "column: done", "T1: Build A", "C1 checked: passed",  # the earlier card's result
                FEEDBACK, INSTRUCTIONS, "only the increment",
            ):
                assert expected in brief, expected
            brief = messages(fake, planner)[0]
            for expected in ('<file path="SPEC-r2.md">', REVISION_SPEC.strip(), '<file path="SPEC.md">', '<file path="PLAN.md">', "CARD-02: number this revision's cards"):
                assert expected in brief, expected

    asyncio.run(scenario())


def test_a_revision_plan_that_breaks_the_numbering_or_depends_on_another_revision_is_returned_with_the_errors(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app:
            vault, _, _, planner = await revision_in_planning(app, fake)
            renumbered = (await mcp(app, planner, "plan_submit", REVISION_PLAN.replace("CARD-02", "CARD-05")))["structuredContent"]["errors"]
            assert renumbered == ["The cards of this revision must continue the Plan's numbering: expected CARD-02 in this order, got CARD-05."]
            foreign = (await mcp(app, planner, "plan_submit", REVISION_PLAN.replace("Depends on:", "Depends on: CARD-01")))["structuredContent"]["errors"]
            assert foreign == ['CARD-02 depends on CARD-01, a card of another revision; "Depends on:" cites only cards of this revision.']
            assert vault.read_plan().status == "under_development"  # nothing stored
            assert (await mcp(app, planner, "plan_submit", REVISION_PLAN))["isError"] is False
            await app.state.engine.approve(PROJECT, 1, "PLAN")
            assert [(c.id, c.revision) for c in vault.list_cards()] == [("CARD-01", 1), ("CARD-02", 2)]
            assert "revision: 2" in vault.card_path("CARD-02").read_text() and "revision" not in vault.card_path("CARD-01").read_text()

    asyncio.run(scenario())
