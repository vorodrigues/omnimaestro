"""`Merge` of a published Plan's PR through the API (SPEC-3 "Merge do PR"), against the fake Omnigent and a simulated
GitHub (tests/test_gitops.py FakePullRequests); `origin` is a local bare repo."""

import asyncio
import subprocess

from omnimaestro.core.authority import _owe
from omnimaestro.gitops import UNPUSHED
from test_api_actions import api
from test_core import PROJECT, fake, kinds, out, project, running, until  # noqa: F401 (fixtures)
from test_core_cards import DAG_PLAN, assigned, finish, to_backlog
from test_gitops import refuse_with_a_failed_check

ONE_CARD_PLAN = DAG_PLAN.split("### CARD-02")[0].replace("CARD-01 → CARD-02; CARD-03 is independent.", "CARD-01 alone.")
MERGE = f"/api/projects/{PROJECT}/plans/1/merge"


async def published(app, fake):
    """A one-card Plan played to Done and published (its PR open); returns its vault."""
    vault = await to_backlog(app, fake, ONE_CARD_PLAN)
    await assigned(app, vault, "CARD-01")
    await finish(app, fake, vault, "CARD-01")
    await until(lambda: "plan_published" in kinds(app))
    return vault


async def plan_row(http) -> dict:
    board = (await http.get("/api/board")).json()
    return next(plan for row in board["projects"] if row["name"] == PROJECT for plan in row["plans"])


def remote_head(project) -> str:
    remote = project.parent.parent / "remote.git"
    return subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "omnimaestro/plan-001"], capture_output=True, text=True).stdout.strip()


def test_merge_results_through_the_api(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            prs, states, url = app.state.prs, app.state.registry.pr_states, "https://example.test/pr/1"
            assert (await plan_row(http))["pr_state"] == "open"
            refuse_with_a_failed_check(prs)
            refused = (await http.post(MERGE)).json()
            assert refused["state"] == "refused" and refused["refusal"]["reason"] == "Required checks are pending or failing"
            row = await plan_row(http)
            assert (row["pr_state"], row["pr_refusal"]) == ("refused", refused["refusal"])  # recorded as the last refusal
            assert row["pr_refusal"]["checks"][0]["name"] == "tests" and len(row["pr_refusal"]["checks"][0]["log"].splitlines()) == 50
            assert [c["author"] for c in row["pr_refusal"]["comments"]] == ["alice", "bob"]
            prs.github["state"] = "CLOSED"
            assert (await http.post(MERGE)).json()["state"] == "closed"
            assert (await plan_row(http))["pr_state"] == "closed"
            states.record_state(vault, url, "open")
            prs.github["state"], prs.refuse = "MERGED", None  # merged on GitHub meanwhile
            assert (await http.post(MERGE)).json()["state"] == "merged" and prs.merged == []
            states.record_state(vault, url, "open")
            prs.github["state"] = "OPEN"
            assert (await http.post(MERGE)).json() == {"project": PROJECT, "number": 1, "state": "merged", "refusal": None}
            assert prs.merged == ["https://example.test/pr/1"]
            assert [k for k in kinds(app) if k.startswith("pull_request_")] == [
                "pull_request_recorded", "pull_request_refused", "pull_request_closed", "pull_request_merged", "pull_request_merged",
            ]

    asyncio.run(scenario())


def test_the_state_and_last_refusal_survive_a_restart_without_any_commit(project, fake):
    async def first_run():
        async with running(project.parent, fake) as app, api(app) as http:
            await published(app, fake)
            worktree = app.state.registry.gits[PROJECT].plan_worktree(1)
            before = out(project, "log", "--all", "--format=%H"), out(worktree, "status", "--porcelain"), out(project, "status", "--porcelain")
            refuse_with_a_failed_check(app.state.prs)
            refusal = (await http.post(MERGE)).json()["refusal"]
            return before, refusal, worktree

    before, refusal, worktree = asyncio.run(first_run())

    async def second_run():
        async with running(project.parent, fake) as app, api(app) as http:
            row = await plan_row(http)
            assert (row["pr_state"], row["pr_refusal"]) == ("refused", refusal)

    asyncio.run(second_run())
    # No commit on any branch, and nothing new in the Plan worktree or the main checkout.
    assert (out(project, "log", "--all", "--format=%H"), out(worktree, "status", "--porcelain"), out(project, "status", "--porcelain")) == before


def test_a_merged_plan_keeps_only_its_own_worktree_and_branch_and_is_never_pushed_nor_committed_again(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            git = app.state.registry.gits[PROJECT]
            card_worktree = git.card_worktree(1, "CARD-01")
            assert card_worktree.is_dir()
            assert (await http.post(MERGE)).json()["state"] == "merged"

            assert not card_worktree.exists() and "card" not in out(project, "worktree", "list")
            assert out(project, "for-each-ref", "--format=%(refname:short)", "refs/heads").split() == ["main", "omnimaestro/plan-001"]
            assert git.plan_worktree(1).is_dir() and vault.path.is_dir()
            # A commit on the Plan branch and an owed vault commit: neither is pushed nor made.
            pushed, head = remote_head(project), out(project, "rev-parse", "omnimaestro/plan-001")
            out(git.plan_worktree(1), "-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-q", "--allow-empty", "-m", "late")
            vault.update_card("CARD-01", lambda c: c.owed.append(_owe("commit", c.gen, transition="card_done")), bookkeeping=True)
            await asyncio.sleep(0.6)  # several ticks
            assert remote_head(project) == pushed
            assert out(project, "rev-list", "--count", f"{head}..omnimaestro/plan-001") == "1"  # only the manual commit

            # Merge again: nothing changes.
            events, state = len(app.state.published), app.state.registry.pr_states.history(vault)
            assert (await http.post(MERGE)).json()["state"] == "merged"
            assert app.state.prs.merged == ["https://example.test/pr/1"] and len(app.state.published) == events
            assert app.state.registry.pr_states.history(vault) == state

    asyncio.run(scenario())


def test_merge_is_refused_while_the_plan_has_unpushed_commits(project, fake):
    async def scenario():
        async with running(project.parent, fake) as app, api(app) as http:
            vault = await published(app, fake)
            git = app.state.registry.gits[PROJECT]
            git.push_plan = lambda number: None  # the push of the new commit does not happen yet
            out(git.plan_worktree(1), "-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-q", "--allow-empty", "-m", "late")

            response = await http.post(MERGE)
            assert response.status_code == 409 and response.json()["detail"] == UNPUSHED
            assert (await plan_row(http))["merge_blocked"] == UNPUSHED
            assert app.state.prs.merged == [] and [(r["state"], r["refusals"]) for r in app.state.registry.pr_states.history(vault)] == [("open", [])]

    asyncio.run(scenario())
