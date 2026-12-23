"""Git layer: Plan/card branches and worktrees, vault commits, card merges, push + PR, PR merge, Reject and Project creation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from omnimaestro.projects import Project
from omnimaestro.vault import _LOCK as VAULT_LOCK
from omnimaestro.vault import PLAN_DIR_RE, VAULT_DIR, PlanVault, default_branch

FALLBACK_IDENTITY = {"user.name": "Omnimaestro", "user.email": "omnimaestro@localhost"}
CARD_ID_RE = re.compile(r"^CARD-(\d{2})$")
# Vault commit message per transition; `{card}` is the card id.
TRANSITIONS = {
    "spec_approved": "SPEC approved",
    "plan_approved": "PLAN approved",
    "card_merged": "{card} merged",
    "card_done": "{card} done",
    "card_blocked": "{card} blocked",
    "revision_rejected": "revision rejected",
}

ACTIONS_JOB_RE = re.compile(r"/actions/runs/(\d+)(?:/job/(\d+))?")
LOG_LINES = 50  # last lines of a failed check's log kept in the merge feedback
# Why GitHub refused a merge, in the order they are told apart (SPEC-3 "Ação `Merge`").
MERGE_REFUSALS = {
    "conflict": "The pull request conflicts with the base branch",
    "checks": "Required checks are pending or failing",
    "review": "A review is required or changes were requested",
    "protection": "A branch protection rule blocks the merge",
}
UNPUSHED = "The Plan has commits not pushed to its pull request yet"

# Serializes the operations that write to a worktree's index (commit, merge, worktree add/remove).
_LOCK = threading.RLock()


class GitError(Exception):
    """A git/gh command failed or a git operation is invalid."""


def _run(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if check and result.returncode:
        raise GitError(f"git {' '.join(args)} failed in {cwd}: {(result.stderr or result.stdout).strip()}")
    return result


NO_HOOKS = ["-c", "core.hooksPath=/dev/null"]  # engine-internal commits/merges skip the Project hooks (user-approved)


def identity_args(repo: Path) -> list[str]:
    """The repo's configured identity, or the fixed Omnimaestro one for whatever is not configured."""
    args = []
    for key, value in FALLBACK_IDENTITY.items():
        if not _run(repo, "config", "--get", key, check=False).stdout.strip():
            args += ["-c", f"{key}={value}"]
    return args


def plan_branch(number: int) -> str:
    return f"omnimaestro/plan-{number:03d}"


def card_branch(number: int, card_id: str) -> str:
    match = CARD_ID_RE.match(card_id)
    if not match:
        raise GitError(f"invalid card id {card_id!r}; expected CARD-<kk>")
    return f"{plan_branch(number)}-card-{match.group(1)}"


def default_worktrees_dir(root: Path) -> Path:
    """Per-user state dir (outside every Project and the Root), one worktrees dir per Root."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "omnimaestro" / "worktrees" / hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]


# --- Pull requests ------------------------------------------------------------


class PullRequestProvider(Protocol):
    def find_open(self, repo: Path, head: str) -> str | None:
        """URL of the open PR whose head is `head`, if any."""

    def create(self, repo: Path, head: str, base: str, title: str, body: str) -> str:
        """Open a PR and return its URL."""

    def view(self, repo: Path, url: str) -> dict:
        """`state` (OPEN, MERGED, CLOSED), `mergeable`, `reviewDecision`, and `comments` and `reviews` ({author: {login}, body})."""

    def merge(self, repo: Path, url: str) -> None:
        """Merge with a merge commit; GitError with GitHub's message when the merge is refused."""

    def checks(self, repo: Path, url: str) -> list[dict]:
        """The PR checks: `name`, `bucket` (pass, fail, pending, skipping, cancel) and `link`."""

    def failed_log(self, repo: Path, link: str) -> str | None:
        """The failed-step log of the GitHub Actions job behind a check link, if there is one."""


class GhPullRequests:
    """PRs through the GitHub CLI, run inside the repo so `gh` resolves it from `origin`."""

    def _gh(self, repo: Path, *args: str) -> str:
        result = subprocess.run(["gh", *args], cwd=repo, capture_output=True, text=True)
        if result.returncode:
            raise GitError(f"gh {' '.join(args[:2])} failed in {repo}: {(result.stderr or result.stdout).strip()}")
        return result.stdout.strip()

    def find_open(self, repo: Path, head: str) -> str | None:
        return self._gh(repo, "pr", "list", "--head", head, "--state", "open", "--json", "url", "--jq", ".[0].url // empty") or None

    def create(self, repo: Path, head: str, base: str, title: str, body: str) -> str:
        return self._gh(repo, "pr", "create", "--head", head, "--base", base, "--title", title, "--body", body).splitlines()[-1]

    def view(self, repo: Path, url: str) -> dict:
        return json.loads(self._gh(repo, "pr", "view", url, "--json", "state,mergeable,reviewDecision,comments,reviews"))

    def merge(self, repo: Path, url: str) -> None:
        result = subprocess.run(["gh", "pr", "merge", url, "--merge"], cwd=repo, capture_output=True, text=True)
        if result.returncode:
            raise GitError((result.stderr or result.stdout).strip() or f"gh pr merge exited with {result.returncode}")

    def checks(self, repo: Path, url: str) -> list[dict]:
        # Exits non-zero with failing (1) or pending (8) checks; the JSON is still printed.
        result = subprocess.run(["gh", "pr", "checks", url, "--json", "name,bucket,link"], cwd=repo, capture_output=True, text=True)
        return json.loads(result.stdout) if result.stdout.strip().startswith("[") else []

    def failed_log(self, repo: Path, link: str) -> str | None:
        match = ACTIONS_JOB_RE.search(link or "")
        if not match:
            return None
        job = ["--job", match.group(2)] if match.group(2) else []
        result = subprocess.run(["gh", "run", "view", match.group(1), *job, "--log-failed"], cwd=repo, capture_output=True, text=True)
        return result.stdout if result.returncode == 0 and result.stdout.strip() else None


# --- Plans and cards ------------------------------------------------------------


@dataclass(frozen=True)
class MergeResult:
    merged: bool
    conflicts: tuple[str, ...] = ()  # conflicting files when not merged
    commit: str | None = None  # Plan branch HEAD after the merge


@dataclass(frozen=True)
class PullRequestMerge:
    state: str  # merged | closed | open (the merge was refused)
    refusal: dict | None = None  # reason, message, checks, comments and feedback (text) of a refusal


def merge_feedback(reason: str, message: str, checks: list[dict], comments: list[dict]) -> str:
    """The PR feedback of a refused merge as text (what a fix starts from)."""
    lines = [f"Merge refused: {reason}.", *([f"GitHub: {message}"] if message else [])]
    if checks:
        lines += ["", "Failed checks:"]
        for check in checks:
            lines.append(f"- {check['name']}: {check['link'] or 'no link'}")
            if check["log"]:
                lines += ["  ```", *(f"  {line}" for line in check["log"].splitlines()), "  ```"]
    if comments:
        lines += ["", "Comments and reviews:", *(f"- {c['author']}: {c['body']}" for c in comments)]
    return "\n".join(lines) + "\n"


def pull_request_comments(pr: dict) -> list[dict]:
    """The comments and reviews of a `gh pr view` answer with a text: {author, body}."""
    return [
        {"author": (item.get("author") or {}).get("login") or "unknown", "body": item["body"].strip()}
        for item in [*(pr.get("comments") or []), *(pr.get("reviews") or [])] if (item.get("body") or "").strip()
    ]


class ProjectGit:
    """Git operations of one Project. Worktrees live in `<worktrees_root>/<project>/plan-<nnn>[-card-<kk>]`."""

    def __init__(self, project_dir: Path, worktrees_root: Path, *, versioning: bool = True, prs: PullRequestProvider | None = None):
        self.project_dir = project_dir
        self.worktrees = worktrees_root / project_dir.name
        self.versioning = versioning
        self.prs = prs or GhPullRequests()

    def plan_worktree(self, number: int) -> Path:
        return self.worktrees / plan_branch(number).removeprefix("omnimaestro/")

    def card_worktree(self, number: int, card_id: str) -> Path:
        return self.worktrees / card_branch(number, card_id).removeprefix("omnimaestro/")

    def _registered_worktrees(self) -> dict[Path, str | None]:
        """Linked worktrees (the main checkout excluded) -> checked-out branch."""
        worktrees, path = {}, None
        for line in _run(self.project_dir, "worktree", "list", "--porcelain").stdout.splitlines():
            if line.startswith("worktree "):
                path = Path(line.removeprefix("worktree ")).resolve()
                worktrees[path] = None
            elif line.startswith("branch "):
                worktrees[path] = line.removeprefix("branch refs/heads/")
        worktrees.pop(self.project_dir.resolve(), None)
        return worktrees

    def _branch_exists(self, branch: str) -> bool:
        return self._ref_exists(f"refs/heads/{branch}")

    def _ref_exists(self, ref: str) -> bool:
        return _run(self.project_dir, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0

    def _rev(self, ref: str) -> str:
        return _run(self.project_dir, "rev-parse", ref).stdout.strip()

    def create_plan_worktree(self, number: int) -> Path:
        """Branch `omnimaestro/plan-<nnn>` from the updated `origin/<default>` (else the local default branch), checked out in the Plan worktree (idempotent)."""
        path, branch = self.plan_worktree(number), plan_branch(number)
        base = default_branch(self.project_dir)
        if not self._branch_exists(branch):
            # Updates only `origin/<base>`: the local default branch and the main checkout are never touched. Offline, the
            # last known `origin/<base>` is used.
            _run(self.project_dir, "fetch", "--quiet", "origin", base, check=False)
        with _LOCK:
            if path.resolve() in self._registered_worktrees():
                return path
            path.parent.mkdir(parents=True, exist_ok=True)
            if self._branch_exists(branch):
                _run(self.project_dir, "worktree", "add", str(path), branch)
            else:
                start = f"origin/{base}" if self._ref_exists(f"refs/remotes/origin/{base}") else base
                _run(self.project_dir, "worktree", "add", "--no-track", "-b", branch, str(path), start)
            return path

    def create_card_worktree(self, number: int, card_id: str) -> Path:
        """Branch `omnimaestro/plan-<nnn>-card-<kk>` from the Plan branch HEAD, in a worktree without `.omnimaestro/` (idempotent)."""
        path, branch, plan = self.card_worktree(number, card_id), card_branch(number, card_id), plan_branch(number)
        with _LOCK:
            if path.resolve() in self._registered_worktrees():
                if path.is_dir():
                    return path
                _run(self.project_dir, "worktree", "prune")  # registered but deleted: add it again
            if not self._branch_exists(plan):
                raise GitError(f"{plan} does not exist; create the Plan worktree first")
            path.parent.mkdir(parents=True, exist_ok=True)
            add = [str(path), branch] if self._branch_exists(branch) else ["-b", branch, str(path), plan]
            # Check out only after the sparse patterns are set, so the vault never lands on disk.
            _run(self.project_dir, "worktree", "add", "--no-checkout", *add)
            _run(path, "sparse-checkout", "set", "--no-cone", "/*", f"!/{VAULT_DIR}/")
            _run(path, "checkout")
            return path

    def commit_vault(self, plan: PlanVault, transition: str, card_id: str | None = None) -> str | None:
        """Commit only `plan`'s vault directory on the Plan branch, in the Plan worktree.

        Returns the new commit, or None when vault versioning is off or nothing changed.
        """
        if not self.versioning:
            return None
        if transition not in TRANSITIONS or ("{card}" in TRANSITIONS[transition]) != (card_id is not None):
            raise GitError(f"invalid vault commit: transition {transition!r}, card {card_id!r}")
        worktree = self.plan_worktree(plan.number).resolve()
        if not plan.path.resolve().is_relative_to(worktree):
            raise GitError(f"{plan.id}: {plan.path} is not in the Plan worktree {worktree}")
        relative = plan.path.resolve().relative_to(worktree).as_posix()
        # No vault write (atomic temp file + replace) may run while git stages and commits the vault. Lock order: git,
        # then vault: the vault lock is never held while waiting for git (slow worktree or Reject work), so a vault
        # writer (the engine authority on the event loop) waits only for this add and commit.
        with _LOCK, VAULT_LOCK:
            _run(worktree, "add", "--all", "--", relative)
            if _run(worktree, "diff", "--cached", "--quiet", "--", relative, check=False).returncode == 0:
                return None
            message = f"{plan.id}: {TRANSITIONS[transition].format(card=card_id)}"
            _run(worktree, *NO_HOOKS, *identity_args(worktree), "commit", "--quiet", "-m", message, "--", relative)
            return _run(worktree, "rev-parse", "HEAD").stdout.strip()

    def merge_card(self, number: int, card_id: str) -> MergeResult:
        """Merge the card branch into the Plan branch, in the Plan worktree.

        Conflicts are detected without touching the worktree (`git merge-tree`), so a conflicting
        merge leaves the Plan worktree exactly as it was.
        """
        worktree, card, plan = self.plan_worktree(number), card_branch(number, card_id), plan_branch(number)
        with _LOCK:
            base = _run(worktree, "merge-base", "HEAD", card).stdout.strip()
            if self._foreign_vault_changes(worktree, number, base, card):
                raise GitError(f"{card} changes {VAULT_DIR}/; card branches must never touch the vault")
            probe = _run(worktree, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", "HEAD", card, check=False)
            if probe.returncode == 1:
                return MergeResult(False, tuple(dict.fromkeys(name for name in probe.stdout.split("\0")[1:] if name)))
            if probe.returncode:
                raise GitError(f"git merge-tree failed in {worktree}: {probe.stderr.strip()}")
            message = f"PLAN-{number:03d}: merge {card_id}"
            # Vault changes left staged (e.g. a crash mid-commit) would make the merge refuse to run; they stay in the worktree.
            _run(worktree, "reset", "--quiet", "--", VAULT_DIR, check=False)
            merge = _run(worktree, *NO_HOOKS, *identity_args(worktree), "merge", "--no-ff", "--no-edit", "-m", message, card, check=False)
            if merge.returncode:
                _run(worktree, "merge", "--abort", check=False)
                raise GitError(f"merging {card} into {plan} failed: {(merge.stderr or merge.stdout).strip()}")
            return MergeResult(True, commit=_run(worktree, "rev-parse", "HEAD").stdout.strip())

    def _foreign_vault_changes(self, worktree: Path, number: int, base: str, card: str) -> bool:
        """`card` changes the Plan's own vault directory, or the vault with content not identical to `origin/<default>`."""
        changed = _run(worktree, "diff", "--no-renames", "--name-only", "-z", base, card, "--", VAULT_DIR).stdout.split("\0")
        changed = [name for name in changed if name]
        if not changed:
            return False
        own = f"{VAULT_DIR}/plans/"
        for name in changed:
            parts = name.removeprefix(own).split("/", 1) if name.startswith(own) else []
            match = PLAN_DIR_RE.match(parts[0]) if len(parts) == 2 else None
            if match and int(match.group(1)) == number:
                return True
        upstream = f"refs/remotes/origin/{default_branch(self.project_dir)}"
        if not self._ref_exists(upstream):
            return True
        # `--literal-pathspecs`: the changed names are paths, never globs.
        return bool(_run(worktree, "--literal-pathspecs", "diff", "--no-renames", "--name-only", card, upstream, "--", *changed).stdout.strip())

    def publish_plan(self, number: int, title: str, body: str) -> str:
        """Push the Plan branch to `origin` and open its PR against the default branch, unless one is open. Returns the PR URL."""
        worktree, branch = self.plan_worktree(number), plan_branch(number)
        self.push_plan(number)
        return self.prs.find_open(worktree, branch) or self.prs.create(worktree, branch, default_branch(self.project_dir), title, body)

    def pull_request_state(self, number: int, url: str) -> str:
        """`open`, `merged` or `closed`, as GitHub shows the PR now."""
        return self.prs.view(self.plan_worktree(number), url)["state"].lower()

    def pull_request_comments(self, number: int, url: str) -> list[dict]:
        """The PR's current comments and reviews ({author, body}), as GitHub shows them now."""
        return pull_request_comments(self.prs.view(self.plan_worktree(number), url))

    def push_plan(self, number: int) -> None:
        _run(self.plan_worktree(number), "push", "--set-upstream", "origin", plan_branch(number))

    def plan_unpushed(self, number: int) -> bool:
        """The local Plan branch has commits its `origin` counterpart (as last pushed) does not."""
        branch = plan_branch(number)
        ahead = _run(self.plan_worktree(number), "rev-list", "--count", f"origin/{branch}..{branch}", check=False)
        return ahead.returncode != 0 or int(ahead.stdout.strip() or 0) > 0

    def merge_pull_request(self, number: int, url: str) -> PullRequestMerge:
        """Merge the Plan's PR (merge commit): `merged` (also when GitHub already merged it), `closed`, or `open` with the
        refusal and the PR feedback (failed checks with the last LOG_LINES of their log, comments and reviews)."""
        worktree = self.plan_worktree(number)
        pr = self.prs.view(worktree, url)
        if pr.get("state") in ("MERGED", "CLOSED"):
            return PullRequestMerge(pr["state"].lower())
        try:
            self.prs.merge(worktree, url)
            return PullRequestMerge("merged")
        except GitError as error:
            message = str(error)
        checks = self.prs.checks(worktree, url)
        failed = [check for check in checks if check.get("bucket") in ("fail", "cancel")]
        if pr.get("mergeable") == "CONFLICTING":
            reason = "conflict"
        elif failed or any(check.get("bucket") == "pending" for check in checks):
            reason = "checks"
        elif pr.get("reviewDecision") in ("REVIEW_REQUIRED", "CHANGES_REQUESTED"):
            reason = "review"
        else:
            reason = "protection"
        failed = [
            {"name": check.get("name") or "", "link": check.get("link") or None,
             "log": "\n".join(log.splitlines()[-LOG_LINES:]) if (log := self.prs.failed_log(worktree, check.get("link") or "")) else None}
            for check in failed
        ]
        comments = pull_request_comments(pr)
        refusal = {
            "reason": MERGE_REFUSALS[reason], "kind": reason, "message": message, "checks": failed, "comments": comments,
            "feedback": merge_feedback(MERGE_REFUSALS[reason], message, failed, comments),
        }
        return PullRequestMerge("open", refusal)

    def remove_card_worktrees(self, number: int) -> None:
        """Remove the worktrees and local branches of the Plan's cards; the Plan's own stay (idempotent)."""
        own = re.compile(rf"^{re.escape(plan_branch(number))}-card-\d{{2}}$")
        with _LOCK:
            self._remove(own, list(self.worktrees.glob(f"{self.plan_worktree(number).name}-card-*")))

    def reject_plan(self, plan: PlanVault) -> None:
        """Remove the Plan's and its cards' worktrees, their local branches and the Plan folder; drop it from the index (idempotent)."""
        own = re.compile(rf"^{re.escape(plan_branch(plan.number))}(-card-\d{{2}})?$")
        with _LOCK:
            self._remove(own, [self.plan_worktree(plan.number), *self.worktrees.glob(f"{self.plan_worktree(plan.number).name}-card-*")])
            shutil.rmtree(plan.path, ignore_errors=True)
            if plan.index is not None:
                plan.index.refresh_plan(plan.project, plan.path)

    def _remove(self, own: re.Pattern, leftovers: list[Path]) -> None:
        """Remove the worktrees with a branch matching `own`, the `leftovers` of an interrupted run, and those branches."""
        for path, branch in self._registered_worktrees().items():
            if branch and own.match(branch):
                _run(self.project_dir, "worktree", "remove", "--force", str(path))
        for path in leftovers:
            shutil.rmtree(path, ignore_errors=True)
        _run(self.project_dir, "worktree", "prune")
        for branch in _run(self.project_dir, "for-each-ref", "--format=%(refname:short)", "refs/heads/omnimaestro/").stdout.split():
            if own.match(branch):
                _run(self.project_dir, "branch", "-D", branch)


# --- Projects -----------------------------------------------------------------


def create_project(root: Path, name: str, remote: str) -> Project:
    """*Create*: `git init <root>/<name>` with `origin` = `remote`, plus an initial commit pushed to it."""
    return _new_project(root, name, remote, clone=False)


def clone_project(root: Path, name: str, url: str) -> Project:
    """*Clone*: `git clone <url> <root>/<name>` (an empty remote gets the same initial commit as *Create*)."""
    return _new_project(root, name, url, clone=True)


def _new_project(root: Path, name: str, remote: str, *, clone: bool) -> Project:
    name, remote = name.strip(), remote.strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise GitError(f"invalid Project name {name!r}")
    if not remote:
        raise GitError("a remote URL is required")
    target = root / name
    if target.exists():
        raise GitError(f"{target} already exists")
    try:
        if clone:
            _run(root, "clone", "--quiet", "--", remote, str(target))
        else:
            branch = _run(root, "config", "--get", "init.defaultBranch", check=False).stdout.strip() or "main"
            _run(root, "init", "--quiet", f"--initial-branch={branch}", str(target))
            _run(target, "remote", "add", "origin", remote)
        if _run(target, "rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode:
            _bootstrap(target)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return Project(name=name, path=target)


def _bootstrap(repo: Path) -> None:
    """Give an empty repo a default branch on `origin` for Plan branches and PRs."""
    branch = _run(repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
    _run(repo, *identity_args(repo), "commit", "--quiet", "--allow-empty", "-m", "Initial commit")
    _run(repo, "push", "--quiet", "--set-upstream", "origin", branch)
    _run(repo, "remote", "set-head", "origin", branch)
