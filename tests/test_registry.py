import pytest

from omnimaestro.index import Index
from omnimaestro.projects import Project
from omnimaestro.registry import Registry
from omnimaestro.vault import PlanVault, VaultError


@pytest.fixture
def layout(tmp_path):
    """Main checkout with PLAN-001; Plan worktrees plan-001 (its live copy) and plan-002 (which also carries a stale PLAN-001)."""
    main, worktrees = tmp_path / "alpha", tmp_path / "worktrees"
    PlanVault.at(main, 1, "first", "alpha").create(session_id="main-copy")
    PlanVault.at(worktrees / "alpha" / "plan-001", 1, "first", "alpha").create(session_id="live")
    PlanVault.at(worktrees / "alpha" / "plan-002", 1, "first", "alpha").create(session_id="stale")
    PlanVault.at(worktrees / "alpha" / "plan-002", 2, "second", "alpha").create(session_id="second")
    PlanVault.at(worktrees / "alpha" / "plan-002-card-01", 2, "second", "alpha").create(session_id="card-worktree")
    index = Index(tmp_path / "index.sqlite")
    return [Project("alpha", main)], index, worktrees


def test_versioned_plans_come_from_their_plan_worktree(layout):
    projects, index, worktrees = layout
    registry = Registry(projects, index, worktrees, versioning=True)

    assert registry.plan_dirs("alpha") == [
        worktrees / "alpha" / "plan-001" / ".omnimaestro" / "plans" / "PLAN-001-first",
        worktrees / "alpha" / "plan-002" / ".omnimaestro" / "plans" / "PLAN-002-second",
    ]
    vault = registry.plan_vault("alpha", 1)
    assert vault.read_spec().session_id == "live" and vault.index is index

    registry.rebuild_index()
    assert [(row["number"], row["spec_session_id"]) for row in index.plans("alpha")] == [(1, "live"), (2, "second")]


def test_without_versioning_plans_come_from_the_main_checkout(layout):
    projects, index, worktrees = layout
    registry = Registry(projects, index, worktrees, versioning=False)

    assert registry.plan_dirs("alpha") == [projects[0].path / ".omnimaestro" / "plans" / "PLAN-001-first"]
    assert registry.plan_vault("alpha", 1).read_spec().session_id == "main-copy"
    with pytest.raises(VaultError, match="unknown Plan PLAN-002"):
        registry.plan_vault("alpha", 2)
    with pytest.raises(VaultError, match="unknown Project"):
        registry.plan_vault("beta", 1)
