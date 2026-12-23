"""Where each Project's Plan vaults live on disk, and the Plan vaults bound to the shared index."""

from __future__ import annotations

import re
from pathlib import Path

from omnimaestro.gitops import ProjectGit
from omnimaestro.index import Index
from omnimaestro.pr_state import PullRequestStates
from omnimaestro.projects import Project
from omnimaestro.vault import PlanVault, VaultError, plan_dirs

PLAN_WORKTREE_RE = re.compile(r"^plan-(\d{3,})$")  # card worktrees (`plan-<nnn>-card-<kk>`) never hold a vault


class Registry:
    def __init__(
        self, projects: list[Project], index: Index, worktrees_root: Path, *, versioning: bool, pr_states: PullRequestStates | None = None,
    ):
        self.projects = {project.name: project for project in projects}
        self.index = index
        self.pr_states = pr_states  # each Plan's PR history: one record per published revision (set by the app)
        self.versioning = versioning
        self.worktrees_root = worktrees_root
        self.gits = {project.name: ProjectGit(project.path, worktrees_root, versioning=versioning) for project in projects}

    def add_project(self, project: Project) -> None:
        """A Project created or cloned while the app runs."""
        self.gits[project.name] = ProjectGit(project.path, self.worktrees_root, versioning=self.versioning)
        self.projects[project.name] = project

    def plan_dirs(self, project: str) -> list[Path]:
        """Authoritative directory of each Plan of `project`: its Plan worktree when versioned, else the main checkout."""
        found = {PlanVault(path, project).number: path for path in plan_dirs(self.projects[project].path)}
        if self.versioning:
            worktrees = self.gits[project].worktrees
            for worktree in sorted(worktrees.iterdir()) if worktrees.is_dir() else []:
                match = PLAN_WORKTREE_RE.match(worktree.name)
                for path in plan_dirs(worktree) if match else []:
                    if PlanVault(path, project).number == int(match.group(1)):
                        found[int(match.group(1))] = path
        return [found[number] for number in sorted(found)]

    def plan_vault(self, project: str, number: int) -> PlanVault:
        if project not in self.projects:
            raise VaultError(f"unknown Project {project!r}")
        for path in self.plan_dirs(project):
            vault = PlanVault(path, project, self.index)
            if vault.number == number:
                return vault
        raise VaultError(f"{project}: unknown Plan PLAN-{number:03d}")

    def rebuild_index(self) -> None:
        self.index.rebuild({name: self.plan_dirs(name) for name in self.projects})
