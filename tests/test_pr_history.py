"""The PR history of a Plan (SPEC-3-1 "Histórico do PR", "Estado do PR", "Publicação de uma revision"), against the fake
Omnigent and a simulated GitHub (tests/test_gitops.py FakePullRequests); `origin` is a local bare repo."""

import asyncio
import json

from test_api_actions import api
from test_core import PROJECT, briefed, fake, kinds, mcp, project, running, until  # noqa: F401 (fixtures)
from test_core_cards import assigned, finish
from test_core_merge import MERGE, plan_row, published
from test_core_revisions import FEEDBACK, REVISION_PLAN, REVISION_SPEC
from test_gitops import refuse_with_a_failed_check

FIRST_PR = "https://example.test/pr/1"


async def revision_done(app, fake, vault) -> None:
    """Revision 2, just created, played to its cards Done; returns once its PR record exists."""
    specifier = await briefed(vault, "SPEC")
    assert (await mcp(app, specifier, "spec_submit", REVISION_SPEC))["isError"] is False
    await app.state.engine.approve(PROJECT, 1, "SPEC")
    planner = await briefed(vault, "PLAN")
    assert (await mcp(app, planner, "plan_submit", REVISION_PLAN))["isError"] is False
    await app.state.engine.approve(PROJECT, 1, "PLAN")
    await assigned(app, vault, "CARD-02")
    await finish(app, fake, vault, "CARD-02")
    await until(lambda: len(app.state.registry.pr_states.history(vault)) == 2)


def test_two_refusals_in_a_row_stay_in_the_same_record_and_the_last_one_is_exposed_as_refused(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            refuse_with_a_failed_check(app.state.prs)
            first = (await http.post(MERGE)).json()["refusal"]
            app.state.prs.refuse = "Pull request is not mergeable: the base branch policy prohibits the merge"
            app.state.prs.check_runs = []
            second = (await http.post(MERGE)).json()
            [record] = app.state.registry.pr_states.history(vault)
            assert (record["revision"], record["url"], record["state"]) == (1, FIRST_PR, "open")
            assert record["refusals"] == [first, second["refusal"]] and first["refused_at"] <= second["refusal"]["refused_at"]
            row = await plan_row(http)
            assert (second["state"], row["pr_state"], row["pr_url"], row["pr_refusal"]) == ("refused", "refused", FIRST_PR, second["refusal"])
            assert (row["revise"], row["merge_blocked"]) == (True, None)
            assert kinds(app).count("pull_request_refused") == 2

    asyncio.run(scenario())


def test_a_revision_in_progress_shows_open_without_actions_and_its_publication_on_the_open_pr_records_the_same_url(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            refuse_with_a_failed_check(app.state.prs)
            await http.post(MERGE)
            assert await app.state.engine.create_revision(PROJECT, 1, FEEDBACK, None) == 2
            row = await plan_row(http)
            assert (row["pr_state"], row["pr_url"], row["pr_refusal"]) == ("open", FIRST_PR, None)
            assert (row["revise"], row["merge_blocked"]) == (False, "A revision is in progress")

            await revision_done(app, fake, vault)
            await asyncio.sleep(0.3)  # several ticks: never a second record nor PR
            first, second = app.state.registry.pr_states.history(vault)
            assert (first["state"], len(first["refusals"])) == ("open", 1)
            assert (second["revision"], second["url"], second["state"], second["refusals"]) == (2, FIRST_PR, "open", [])
            assert len(app.state.prs.created) == 1 and kinds(app).count("plan_published") == 1 and kinds(app).count("pull_request_recorded") == 2
            row = await plan_row(http)
            assert (row["pr_state"], row["pr_url"], row["pr_refusal"], row["revise"]) == ("open", FIRST_PR, None, True)
            assert not vault.pr_path.exists()  # no PR.md

    asyncio.run(scenario())


def test_publishing_a_revision_whose_previous_pr_was_merged_opens_a_new_pr(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            app.state.prs.github["state"] = "MERGED"  # merged directly on GitHub: the Plan still shows it open
            assert await app.state.engine.create_revision(PROJECT, 1, FEEDBACK, None) == 2
            await revision_done(app, fake, vault)
            first, second = app.state.registry.pr_states.history(vault)
            assert (first["url"], first["state"]) == (FIRST_PR, "merged")
            assert (second["revision"], second["url"], second["state"], second["refusals"]) == (2, "https://example.test/pr/2", "open", [])
            assert [pr["head"] for pr in app.state.prs.created] == ["omnimaestro/plan-001"] * 2
            assert app.state.prs.created[1]["title"] == app.state.prs.created[0]["title"]
            row = await plan_row(http)
            assert (row["pr_state"], row["pr_url"]) == ("open", "https://example.test/pr/2")
            assert kinds(app).count("plan_published") == 2 and "pull_request_merged" in kinds(app)
            assert not vault.pr_path.exists()

    asyncio.run(scenario())


def test_a_plan_published_before_the_history_reads_as_revision_1(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            refuse_with_a_failed_check(app.state.prs)
            refusal = {k: v for k, v in (await http.post(MERGE)).json()["refusal"].items() if k != "refused_at"}
            # As SPEC-3 left it: PR.md in the Plan directory and {state, refusal} in the state file.
            states = app.state.registry.pr_states
            vault.pr_path.write_text(f"---\nurl: {FIRST_PR}\npublished_at: '2026-12-01T00:00:00.000+00:00'\n---\n# PLAN-001 pull request\n\n{FIRST_PR}\n")
            stored = states.directory / PROJECT / "PLAN-001.json"
            stored.write_text(json.dumps({"state": "open", "refusal": refusal}))
            row = await plan_row(http)
            assert (row["pr_state"], row["pr_url"], row["pr_refusal"], row["revise"]) == ("refused", FIRST_PR, refusal, True)
            assert states.history(vault) == [{
                "revision": 1, "url": FIRST_PR, "published_at": "2026-12-01T00:00:00.000+00:00", "state": "open", "refusals": [refusal],
            }]
            stored.write_text(json.dumps({"state": "open", "refusal": None}))
            assert ((await plan_row(http))["pr_state"], (await plan_row(http))["pr_refusal"]) == ("open", None)
            stored.unlink()  # published, never merged: no state file
            assert (await plan_row(http))["pr_state"] == "open"
            vault.pr_path.unlink()
            assert (await plan_row(http))["pr_state"] is None  # neither PR.md nor history: no record

    asyncio.run(scenario())


def test_a_revision_published_before_the_history_reads_as_that_revision(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            assert await app.state.engine.create_revision(PROJECT, 1, FEEDBACK, None) == 2
            await revision_done(app, fake, vault)
            # As SPEC-3 left a revision pushed to the same PR, then merged: PR.md and {state, refusal}.
            states = app.state.registry.pr_states
            vault.pr_path.write_text(f"---\nurl: {FIRST_PR}\npublished_at: '2026-12-01T00:00:00.000+00:00'\n---\n# PLAN-001 pull request\n\n{FIRST_PR}\n")
            (states.directory / PROJECT / "PLAN-001.json").write_text(json.dumps({"state": "merged", "refusal": None}))
            assert [record["revision"] for record in states.history(vault)] == [2]
            await asyncio.sleep(0.3)  # several ticks: nothing owed, no new PR
            row = await plan_row(http)
            assert (row["pr_state"], row["pr_url"], row["revise"]) == ("merged", FIRST_PR, False)
            assert len(app.state.prs.created) == 1

    asyncio.run(scenario())
