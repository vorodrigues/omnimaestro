import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import git
from omnimaestro.gitops import (
    GhPullRequests, GitError, ProjectGit, card_branch, clone_project, create_project, default_worktrees_dir, plan_branch,
)
from omnimaestro.index import Index
from omnimaestro.projects import discover_projects
from omnimaestro.vault import LogEntry, PlanVault
from plan_samples import VALID_PLAN

PLAN_VAULT = ".omnimaestro/plans/PLAN-001-demo"
IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@localhost")


def out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit_all(repo: Path, message: str) -> None:
    out(repo, "add", "-A")
    out(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-q", "-m", message)


def local_branches(repo: Path) -> list[str]:
    return out(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


def changed_files(repo: Path, commit: str) -> list[str]:
    return out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", f"{commit}^1", commit).splitlines()


class FakePullRequests:
    """Simulated GitHub: `github` is what `gh pr view` shows; `refuse` makes `gh pr merge` fail with that message."""

    def __init__(self):
        self.created: list[dict] = []
        self.github = {"state": "OPEN", "mergeable": "MERGEABLE", "reviewDecision": "", "comments": [], "reviews": []}
        self.refuse: str | None = None
        self.check_runs: list[dict] = []  # gh pr checks: name, bucket, link
        self.logs: dict[str, str] = {}  # check link -> failed-step log
        self.merged: list[str] = []

    def find_open(self, repo, head):
        """The latest PR of `head` while `github` shows it open (a new PR is open)."""
        return next((pr["url"] for pr in reversed(self.created) if pr["head"] == head), None) if self.github["state"] == "OPEN" else None

    def create(self, repo, head, base, title, body):
        self.created.append({"repo": repo, "head": head, "base": base, "title": title, "body": body, "url": f"https://example.test/pr/{len(self.created) + 1}"})
        self.github["state"] = "OPEN"
        return self.created[-1]["url"]

    def view(self, repo, url):
        return dict(self.github)

    def merge(self, repo, url):
        if self.refuse:
            raise GitError(self.refuse)
        self.merged.append(url)
        self.github["state"] = "MERGED"

    def checks(self, repo, url):
        return self.check_runs

    def failed_log(self, repo, link):
        return self.logs.get(link)


@pytest.fixture
def project(root) -> Path:
    """`with-remote` with code and committed guidelines on `main`, pushed to its bare remote."""
    repo = root / "with-remote"
    (repo / "code.txt").write_text("line 1\nline 2\n")
    (repo / ".omnimaestro" / "guidelines").mkdir(parents=True)
    (repo / ".omnimaestro" / "guidelines" / "CODING.md").write_text("# Coding\n")
    commit_all(repo, "initial")
    out(repo, "push", "-q", "origin", "main")
    return repo


@pytest.fixture
def prs() -> FakePullRequests:
    return FakePullRequests()


@pytest.fixture
def pgit(project, tmp_path, prs) -> ProjectGit:
    return ProjectGit(project, tmp_path / "worktrees", prs=prs)


@pytest.fixture
def plan(pgit) -> PlanVault:
    """PLAN-001 created in its Plan worktree."""
    vault = PlanVault.at(pgit.create_plan_worktree(1), 1, "demo", "with-remote")
    vault.create()
    return vault


def approve(plan: PlanVault, pgit: ProjectGit) -> None:
    plan.write_spec(body="# SPEC\n", status="approved")
    pgit.commit_vault(plan, "spec_approved")
    plan.write_plan(body=VALID_PLAN, status="approved")
    plan.create_cards()
    pgit.commit_vault(plan, "plan_approved")


def card_commit(worktree: Path, path: str, text: str) -> None:
    (worktree / path).write_text(text)
    commit_all(worktree, f"edit {path}")


# --- Names and layout -------------------------------------------------------------


def test_branch_names_never_clash_as_refs():
    assert plan_branch(1) == "omnimaestro/plan-001"
    assert card_branch(1, "CARD-02") == "omnimaestro/plan-001-card-02"
    with pytest.raises(GitError):
        card_branch(1, "CARD-2")


def test_default_worktrees_dir_is_per_user_state_and_per_root(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    first, second = default_worktrees_dir(tmp_path / "a"), default_worktrees_dir(tmp_path / "b")
    assert first.parent == tmp_path / "state" / "omnimaestro" / "worktrees"
    assert first != second


def test_plan_worktree_is_outside_the_checkout_and_starts_from_the_default_branch(root, project, pgit):
    path = pgit.create_plan_worktree(1)

    assert path == pgit.worktrees / "plan-001" and not path.resolve().is_relative_to(root.resolve())
    assert out(path, "branch", "--show-current") == "omnimaestro/plan-001"
    assert out(path, "rev-parse", "HEAD") == out(project, "rev-parse", "main")
    assert (path / "code.txt").is_file() and (path / ".omnimaestro" / "guidelines").is_dir()
    assert pgit.create_plan_worktree(1) == path  # idempotent
    assert [p.name for p in discover_projects(root)] == ["with-remote"]


def push_from_clone(project: Path, clone: Path, path: str, text: str) -> str:
    """Commit `path` on `main` in a separate clone of `project`'s origin and push it: `origin` moves ahead of the Project."""
    if not clone.exists():
        out(project, "clone", "-q", out(project, "remote", "get-url", "origin"), str(clone))
    (clone / path).parent.mkdir(parents=True, exist_ok=True)
    (clone / path).write_text(text)
    commit_all(clone, f"add {path}")
    out(clone, "push", "-q", "origin", "main")
    return out(clone, "rev-parse", "HEAD")


def test_plan_branch_starts_from_the_updated_origin_without_touching_the_local_default_branch(project, pgit, tmp_path):
    ahead = push_from_clone(project, tmp_path / "clone", "remote-only.txt", "only on origin\n")
    main, head, status = out(project, "rev-parse", "main"), out(project, "rev-parse", "HEAD"), out(project, "status", "--porcelain")

    path = pgit.create_plan_worktree(1)

    assert out(path, "rev-parse", "HEAD") == ahead and (path / "remote-only.txt").is_file()
    assert (out(project, "rev-parse", "main"), out(project, "rev-parse", "HEAD"), out(project, "status", "--porcelain")) == (main, head, status)
    assert not (project / "remote-only.txt").exists()


def test_offline_plan_branch_starts_from_the_last_known_origin_or_else_the_local_default_branch(project, pgit, tmp_path):
    card_commit(project, "local-only.txt", "not pushed\n")  # the local default branch differs from origin/main
    known = out(project, "rev-parse", "origin/main")
    out(project, "remote", "set-url", "origin", str(tmp_path / "unreachable.git"))

    assert out(pgit.create_plan_worktree(1), "rev-parse", "HEAD") == known
    out(project, "update-ref", "-d", "refs/remotes/origin/main")
    assert out(pgit.create_plan_worktree(2), "rev-parse", "HEAD") == out(project, "rev-parse", "main")


# --- Card worktree ------------------------------------------------------------------


def test_card_worktree_has_no_vault_and_starts_from_the_plan_head(project, pgit, plan):
    plan.write_spec(body="# SPEC\n", status="approved")
    pgit.commit_vault(plan, "spec_approved")
    plan_head = out(project, "rev-parse", "omnimaestro/plan-001")
    assert plan_head != out(project, "rev-parse", "main")

    card = pgit.create_card_worktree(1, "CARD-01")

    assert card == pgit.worktrees / "plan-001-card-01"
    assert not (card / ".omnimaestro").exists()
    assert (card / "code.txt").read_text() == "line 1\nline 2\n"
    assert out(card, "branch", "--show-current") == "omnimaestro/plan-001-card-01"
    assert out(card, "rev-parse", "HEAD") == plan_head
    assert out(card, "status", "--porcelain") == ""  # the vault is hidden, not deleted
    assert pgit.create_card_worktree(1, "CARD-01") == card  # idempotent
    # The main checkout and the Plan worktree are not sparse.
    assert (project / ".omnimaestro" / "guidelines").is_dir() and plan.spec_path.is_file()

    # A later card starts from the Plan HEAD at its own creation time.
    plan.write_plan(body=VALID_PLAN, status="approved")
    plan.create_cards()
    new_head = pgit.commit_vault(plan, "plan_approved")
    assert out(pgit.create_card_worktree(1, "CARD-02"), "rev-parse", "HEAD") == new_head
    assert out(card, "rev-parse", "HEAD") == plan_head


def test_card_worktree_requires_the_plan_branch(pgit):
    with pytest.raises(GitError, match="does not exist"):
        pgit.create_card_worktree(9, "CARD-01")


# --- Merge --------------------------------------------------------------------------


def test_code_only_card_is_merged_without_touching_the_vault(project, pgit, plan):
    approve(plan, pgit)
    card = pgit.create_card_worktree(1, "CARD-01")
    card_commit(card, "code.txt", "line 1 (card 1)\nline 2\n")
    card_commit(card, "new.txt", "new\n")
    plan_worktree = pgit.plan_worktree(1)
    vault_tree = out(plan_worktree, "rev-parse", "HEAD:.omnimaestro")
    plan.update_card("CARD-01", lambda c: setattr(c, "column", "reviewing"))  # uncommitted vault change

    result = pgit.merge_card(1, "CARD-01")

    assert result.merged and result.conflicts == ()
    assert result.commit == out(project, "rev-parse", "omnimaestro/plan-001")
    assert sorted(changed_files(plan_worktree, "HEAD")) == ["code.txt", "new.txt"]
    assert out(plan_worktree, "rev-parse", "HEAD:.omnimaestro") == vault_tree
    assert (plan_worktree / "code.txt").read_text() == "line 1 (card 1)\nline 2\n"
    assert plan.read_card("CARD-01").column == "reviewing"
    assert out(plan_worktree, "status", "--porcelain") == f"M {PLAN_VAULT}/cards/CARD-01-fundacao-do-pacote.md"


@pytest.mark.edge
def test_failing_project_hooks_and_staged_vault_leftovers_never_stop_the_engine_commits_and_merges(project, pgit, plan):
    hooks = project / ".git" / "hooks"
    for name in ("pre-commit", "commit-msg", "pre-merge-commit"):
        (hooks / name).write_text("#!/bin/sh\nexit 1\n")
        (hooks / name).chmod(0o755)
    approve(plan, pgit)
    card = pgit.create_card_worktree(1, "CARD-01")
    (card / "new.txt").write_text("new\n")
    out(card, "add", "-A")
    out(card, "-c", "core.hooksPath=/dev/null", "-c", "user.name=Gen", "-c", "user.email=gen@localhost", "commit", "-q", "-m", "card work")
    plan_worktree = pgit.plan_worktree(1)
    plan.update_card("CARD-01", lambda c: setattr(c, "column", "reviewing"))
    out(plan_worktree, "add", "--all", "--", PLAN_VAULT)  # left staged, as by a crash in the middle of a vault commit

    assert pgit.merge_card(1, "CARD-01").merged
    assert pgit.commit_vault(plan, "card_merged", "CARD-01") is not None
    assert out(plan_worktree, "log", "-2", "--first-parent", "--format=%s").splitlines() == ["PLAN-001: CARD-01 merged", "PLAN-001: merge CARD-01"]
    assert out(plan_worktree, "log", "-1", "--format=%s", "HEAD^^2") == "card work"
    assert out(plan_worktree, "status", "--porcelain") == ""


def test_conflicting_cards_are_detected_and_the_plan_worktree_stays_clean(project, pgit, plan):
    approve(plan, pgit)
    first, second = pgit.create_card_worktree(1, "CARD-01"), pgit.create_card_worktree(1, "CARD-02")
    card_commit(first, "code.txt", "line 1 (card 1)\nline 2\n")
    card_commit(second, "code.txt", "line 1 (card 2)\nline 2\n")
    card_commit(second, "other.txt", "no conflict here\n")
    assert pgit.merge_card(1, "CARD-01").merged
    plan_worktree = pgit.plan_worktree(1)
    head, files = out(plan_worktree, "rev-parse", "HEAD"), (plan_worktree / "code.txt").read_text()

    result = pgit.merge_card(1, "CARD-02")

    assert not result.merged and result.conflicts == ("code.txt",)
    assert out(plan_worktree, "rev-parse", "HEAD") == head
    assert out(plan_worktree, "status", "--porcelain") == ""
    assert not (plan_worktree / "other.txt").exists() and (plan_worktree / "code.txt").read_text() == files
    assert subprocess.run(["git", "-C", str(plan_worktree), "rev-parse", "--verify", "--quiet", "MERGE_HEAD"]).returncode != 0


def test_card_branch_that_changes_the_vault_is_refused(pgit, plan):
    approve(plan, pgit)
    card = pgit.create_card_worktree(1, "CARD-01")
    (card / ".omnimaestro").mkdir()
    (card / ".omnimaestro" / "x.md").write_text("sneaky\n")
    out(card, "add", "--sparse", ".omnimaestro/x.md")
    out(card, "-c", "user.name=T", "-c", "user.email=t@l", "commit", "-q", "-m", "touch vault")

    with pytest.raises(GitError, match="must never touch the vault"):
        pgit.merge_card(1, "CARD-01")


def test_card_bringing_origin_vault_of_another_plan_is_merged_but_never_one_touching_its_own_plan(project, pgit, plan, tmp_path):
    approve(plan, pgit)
    clone = tmp_path / "clone"
    push_from_clone(project, clone, ".omnimaestro/plans/PLAN-002-other/SPEC.md", "# other Plan\n")
    out(project, "fetch", "-q", "origin")
    card = pgit.create_card_worktree(1, "CARD-01")
    out(card, *IDENTITY, "merge", "-q", "--no-edit", "origin/main")

    assert pgit.merge_card(1, "CARD-01").merged
    assert out(pgit.plan_worktree(1), "show", "HEAD:.omnimaestro/plans/PLAN-002-other/SPEC.md") == "# other Plan"

    push_from_clone(project, clone, f"{PLAN_VAULT}/x.md", "own Plan, even from origin\n")
    out(project, "fetch", "-q", "origin")
    card = pgit.create_card_worktree(1, "CARD-02")
    out(card, *IDENTITY, "merge", "-q", "--no-edit", "origin/main")

    with pytest.raises(GitError, match="must never touch the vault"):
        pgit.merge_card(1, "CARD-02")


# --- Vault commits --------------------------------------------------------------------


def test_each_transition_adds_exactly_one_commit_with_only_the_plan_vault(project, pgit, plan):
    plan_worktree = pgit.plan_worktree(1)
    (plan_worktree / "scratch.txt").write_text("not part of any vault commit\n")
    (plan_worktree / "code.txt").write_text("dirty code\n")

    def transition(name: str, card_id: str | None = None) -> None:
        before = out(plan_worktree, "rev-parse", "HEAD")
        commit = pgit.commit_vault(plan, name, card_id)
        assert out(plan_worktree, "rev-list", "--count", f"{before}..HEAD") == "1"
        assert commit == out(project, "rev-parse", "omnimaestro/plan-001")
        files = changed_files(plan_worktree, commit)
        assert files and all(f.startswith(f"{PLAN_VAULT}/") for f in files)
        assert out(plan_worktree, "status", "--porcelain", "--", PLAN_VAULT) == ""

    plan.write_spec(body="# SPEC\n", status="approved")
    transition("spec_approved")
    plan.write_plan(body=VALID_PLAN, status="approved")
    plan.create_cards()
    transition("plan_approved")
    assert sorted(changed_files(plan_worktree, "HEAD")) == [
        f"{PLAN_VAULT}/PLAN.md", f"{PLAN_VAULT}/cards/CARD-01-fundacao-do-pacote.md",
        f"{PLAN_VAULT}/cards/CARD-02-api.md", f"{PLAN_VAULT}/cards/CARD-03-ui.md",
    ]

    card_commit(pgit.create_card_worktree(1, "CARD-01"), "feature.txt", "feature\n")
    assert pgit.merge_card(1, "CARD-01").merged
    plan.add_log_entry("CARD-01", LogEntry(0, "evaluator", "approved", "approved"))
    transition("card_merged", "CARD-01")
    plan.update_card("CARD-01", lambda c: setattr(c, "column", "done"))
    transition("card_done", "CARD-01")
    plan.update_card("CARD-02", lambda c: setattr(c, "attention", "blocked"))
    transition("card_blocked", "CARD-02")

    assert out(plan_worktree, "log", "--first-parent", "--format=%s", "-6").splitlines() == [
        "PLAN-001: CARD-02 blocked", "PLAN-001: CARD-01 done", "PLAN-001: CARD-01 merged",
        "PLAN-001: merge CARD-01", "PLAN-001: PLAN approved", "PLAN-001: SPEC approved",
    ]
    assert out(plan_worktree, "status", "--porcelain") == "M code.txt\n?? scratch.txt"
    assert pgit.commit_vault(plan, "card_done", "CARD-01") is None  # nothing changed: no empty commit


@pytest.mark.edge
def test_card_writes_during_vault_commits_never_break_the_commit(pgit, plan):
    """Atomic card writes (temp file + replace in the cards dir) run concurrently with `git add` of the Plan vault."""
    approve(plan, pgit)
    stop, writes = threading.Event(), []

    def hammer():
        while not stop.is_set():
            plan.update_card("CARD-01", lambda card: setattr(card, "iteration", len(writes) % 3))
            writes.append(1)
            time.sleep(0.001)

    thread = threading.Thread(target=hammer)
    thread.start()
    try:
        for _ in range(80):
            pgit.commit_vault(plan, "card_merged", "CARD-01")  # raised GitError ("unable to stat ...") on a vanished temp file
    finally:
        stop.set()
        thread.join()
    assert len(writes) > 80


def test_invalid_transitions_are_rejected(pgit, plan):
    with pytest.raises(GitError):
        pgit.commit_vault(plan, "spec_submitted")
    with pytest.raises(GitError):
        pgit.commit_vault(plan, "card_done")
    with pytest.raises(GitError):
        pgit.commit_vault(PlanVault.at(pgit.project_dir, 1, "demo", "with-remote"), "spec_approved")  # not in the Plan worktree


def test_no_vault_versioning_never_commits(project, tmp_path, prs):
    pgit = ProjectGit(project, tmp_path / "worktrees", versioning=False, prs=prs)
    pgit.create_plan_worktree(1)
    plan = PlanVault.at(project, 1, "demo", "with-remote")  # vault in the main checkout
    plan.create()
    plan.write_spec(body="# SPEC\n", status="approved")
    head = out(project, "rev-parse", "omnimaestro/plan-001")

    assert pgit.commit_vault(plan, "spec_approved") is None
    assert out(project, "rev-parse", "omnimaestro/plan-001") == head


def test_commits_use_the_repo_identity_or_the_omnimaestro_fallback(project, pgit, plan):
    plan.write_spec(body="# SPEC\n", status="approved")
    pgit.commit_vault(plan, "spec_approved")
    assert out(project, "log", "-1", "--format=%an <%ae>|%cn <%ce>", "omnimaestro/plan-001") == (
        "Omnimaestro <omnimaestro@localhost>|Omnimaestro <omnimaestro@localhost>"
    )

    out(project, "config", "user.name", "Repo User")
    out(project, "config", "user.email", "repo@example.test")
    plan.write_plan(body=VALID_PLAN, status="approved")
    plan.create_cards()
    pgit.commit_vault(plan, "plan_approved")
    assert out(project, "log", "-1", "--format=%an <%ae>", "omnimaestro/plan-001") == "Repo User <repo@example.test>"


# --- Push and PR ----------------------------------------------------------------------


def test_push_reaches_the_bare_remote_and_one_pr_is_opened(root, project, pgit, plan, prs):
    approve(plan, pgit)
    remote = root.parent / "remote.git"

    url = pgit.publish_plan(1, "PLAN-001: Demo", "Body")
    assert url == "https://example.test/pr/1"
    assert out(remote, "rev-parse", "omnimaestro/plan-001") == out(project, "rev-parse", "omnimaestro/plan-001")

    plan.update_card("CARD-01", lambda c: setattr(c, "column", "done"))
    pgit.commit_vault(plan, "card_done", "CARD-01")
    assert pgit.publish_plan(1, "PLAN-001: Demo", "Body") == url  # idempotent: pushes again, no new PR
    assert out(remote, "rev-parse", "omnimaestro/plan-001") == out(project, "rev-parse", "omnimaestro/plan-001")
    assert [(pr["head"], pr["base"], pr["title"], pr["body"]) for pr in prs.created] == [("omnimaestro/plan-001", "main", "PLAN-001: Demo", "Body")]


GH_FAKE = """#!{python}
import json, os, sys
from pathlib import Path
log = Path(os.environ["FAKE_GH_LOG"])
with log.open("a") as f:
    f.write(json.dumps({{"cwd": os.getcwd(), "args": sys.argv[1:]}}) + "\\n")
if sys.argv[1:3] == ["pr", "list"]:
    print(os.environ.get("FAKE_GH_OPEN", ""))
else:
    print("Creating pull request...\\nhttps://github.test/o/r/pull/7")
"""


def test_gh_provider_runs_gh_in_the_repo(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(GH_FAKE.format(python=sys.executable))
    (bin_dir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{Path('/usr/bin')}:{Path('/bin')}")
    monkeypatch.setenv("FAKE_GH_LOG", str(tmp_path / "gh.log"))
    gh = GhPullRequests()

    assert gh.find_open(tmp_path, "omnimaestro/plan-001") is None
    assert gh.create(tmp_path, "omnimaestro/plan-001", "main", "T", "B") == "https://github.test/o/r/pull/7"
    monkeypatch.setenv("FAKE_GH_OPEN", "https://github.test/o/r/pull/7")
    assert gh.find_open(tmp_path, "omnimaestro/plan-001") == "https://github.test/o/r/pull/7"

    calls = [json.loads(line) for line in (tmp_path / "gh.log").read_text().splitlines()]
    assert {Path(c["cwd"]).resolve() for c in calls} == {tmp_path.resolve()}
    assert calls[0]["args"] == ["pr", "list", "--head", "omnimaestro/plan-001", "--state", "open", "--json", "url", "--jq", ".[0].url // empty"]
    assert calls[1]["args"] == ["pr", "create", "--head", "omnimaestro/plan-001", "--base", "main", "--title", "T", "--body", "B"]


# --- Merge of the PR ---------------------------------------------------------------------


FAILED_RUN = "https://github.test/o/r/actions/runs/11/job/22"


def refuse_with_a_failed_check(prs: FakePullRequests) -> None:
    prs.refuse = "Pull request is not mergeable: required status check \"tests\" is failing"
    prs.check_runs = [
        {"name": "tests", "bucket": "fail", "link": FAILED_RUN}, {"name": "lint", "bucket": "pass", "link": "https://github.test/lint"},
    ]
    prs.logs = {FAILED_RUN: "".join(f"log line {n}\n" for n in range(1, 81))}
    prs.github["comments"] = [{"author": {"login": "alice"}, "body": "Please fix the tests."}]
    prs.github["reviews"] = [{"author": {"login": "bob"}, "body": "Changes needed in the loader.", "state": "CHANGES_REQUESTED"}]


def test_merge_results_with_simulated_github(pgit, prs):
    url = "https://example.test/pr/1"
    assert pgit.merge_pull_request(1, url).state == "merged" and prs.merged == [url]  # success, with a merge commit
    prs.merged.clear()
    assert pgit.merge_pull_request(1, url).state == "merged" and prs.merged == []  # already merged on GitHub
    prs.github["state"] = "CLOSED"
    assert pgit.merge_pull_request(1, url).state == "closed" and prs.merged == []

    prs.github["state"] = "OPEN"
    refuse_with_a_failed_check(prs)
    result = pgit.merge_pull_request(1, url)

    assert result.state == "open" and prs.merged == []
    refusal = result.refusal
    assert (refusal["kind"], refusal["reason"]) == ("checks", "Required checks are pending or failing")
    [check] = refusal["checks"]
    assert (check["name"], check["link"]) == ("tests", FAILED_RUN)
    assert check["log"].splitlines() == [f"log line {n}" for n in range(31, 81)]  # the last 50 lines
    assert refusal["comments"] == [{"author": "alice", "body": "Please fix the tests."}, {"author": "bob", "body": "Changes needed in the loader."}]
    for text in ("Merge refused: Required checks are pending or failing.", f"- tests: {FAILED_RUN}", "log line 80", "- alice: Please fix the tests.",
                 "- bob: Changes needed in the loader."):
        assert text in refusal["feedback"]
    assert "log line 30\n" not in refusal["feedback"]


# --- Reject ---------------------------------------------------------------------------


def assert_no_trace(project: Path, pgit: ProjectGit, plan: PlanVault, index: Index) -> None:
    worktrees = out(project, "worktree", "list", "--porcelain")
    assert "plan-001" not in worktrees
    assert local_branches(project) == ["main"]
    assert not plan.path.exists()
    assert not pgit.plan_worktree(1).exists() and list(pgit.worktrees.glob("plan-001*")) == []
    assert index.plans() == [] and index.cards() == []


def test_reject_leaves_no_worktree_branch_or_plan_folder(project, pgit, tmp_path):
    index = Index(tmp_path / "index.sqlite")
    other = PlanVault.at(pgit.create_plan_worktree(2), 2, "other", "with-remote", index)
    other.create()
    plan = PlanVault.at(pgit.create_plan_worktree(1), 1, "demo", "with-remote", index)
    plan.create()
    approve(plan, pgit)
    card_commit(pgit.create_card_worktree(1, "CARD-01"), "dirty.txt", "x\n")
    (pgit.create_card_worktree(1, "CARD-02") / "uncommitted.txt").write_text("x\n")
    assert [p["number"] for p in index.plans()] == [1, 2]

    pgit.reject_plan(plan)

    assert "plan-001" not in out(project, "worktree", "list", "--porcelain")
    assert local_branches(project) == ["main", "omnimaestro/plan-002"]
    assert not plan.path.exists() and list(pgit.worktrees.glob("plan-001*")) == []
    assert [p["number"] for p in index.plans()] == [2] and other.spec_path.is_file()
    pgit.reject_plan(plan)  # idempotent
    pgit.reject_plan(other)
    assert_no_trace(project, pgit, plan, index)


def test_reject_without_vault_versioning_removes_the_main_checkout_folder(project, tmp_path, prs):
    index = Index(tmp_path / "index.sqlite")
    pgit = ProjectGit(project, tmp_path / "worktrees", versioning=False, prs=prs)
    pgit.create_plan_worktree(1)
    plan = PlanVault.at(project, 1, "demo", "with-remote", index)
    plan.create()

    pgit.reject_plan(plan)

    assert_no_trace(project, pgit, plan, index)
    assert (project / ".omnimaestro" / "plans").is_dir()


# --- Projects -------------------------------------------------------------------------


def seeded_remote(tmp_path: Path) -> Path:
    remote, seed = tmp_path / "seeded.git", tmp_path / "seed"
    git("init", "--bare", str(remote))
    git("init", str(seed))
    (seed / "README.md").write_text("hello\n")
    commit_all(seed, "seed")
    out(seed, "push", "-q", str(remote), "main")
    return remote


@pytest.mark.parametrize("remote", ["", "   "])
def test_a_project_without_remote_is_rejected(root, remote):
    before = sorted(root.iterdir())
    for make in (create_project, clone_project):
        with pytest.raises(GitError, match="remote URL is required"):
            make(root, "new", remote)
    assert sorted(root.iterdir()) == before


def test_invalid_name_or_existing_target_or_bad_remote_leave_nothing(root, tmp_path):
    for name in ("", "a/b", ".."):
        with pytest.raises(GitError, match="invalid Project name"):
            create_project(root, name, str(tmp_path / "x.git"))
    with pytest.raises(GitError, match="already exists"):
        create_project(root, "with-remote", str(tmp_path / "x.git"))
    assert (root / "with-remote" / ".git").is_dir()

    before = sorted(root.iterdir())
    with pytest.raises(GitError):
        clone_project(root, "missing", str(tmp_path / "does-not-exist.git"))
    with pytest.raises(GitError):
        create_project(root, "unpushable", str(tmp_path / "does-not-exist.git"))
    assert sorted(root.iterdir()) == before


def test_create_and_clone_give_discovered_projects_ready_for_plans(root, tmp_path, prs):
    empty_remote, other_empty_remote = tmp_path / "empty.git", tmp_path / "other-empty.git"
    git("init", "--bare", str(empty_remote))
    git("init", "--bare", str(other_empty_remote))
    seeded = seeded_remote(tmp_path)

    created = create_project(root, "created", str(empty_remote))
    cloned = clone_project(root, "cloned", str(seeded))
    cloned_empty = clone_project(root, "cloned-empty", str(other_empty_remote))

    assert {p.name for p in discover_projects(root)} == {"with-remote", "created", "cloned", "cloned-empty"}
    assert out(created.path, "remote", "get-url", "origin") == str(empty_remote)
    assert out(empty_remote, "log", "--format=%s", "main") == "Initial commit"
    assert (cloned.path / "README.md").read_text() == "hello\n"
    for project in (created, cloned, cloned_empty):
        assert out(project.path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") == "origin/main"
        worktree = ProjectGit(project.path, tmp_path / "worktrees", prs=prs).create_plan_worktree(1)
        assert out(worktree, "rev-parse", "HEAD") == out(project.path, "rev-parse", "main")
