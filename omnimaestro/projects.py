import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Project:
    name: str
    path: Path


def _git(path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)


def _is_repo_root(path: Path) -> bool:
    # A plain folder inside an enclosing repo must not count as a repo of its own.
    result = _git(path, "rev-parse", "--show-toplevel")
    return result.returncode == 0 and Path(result.stdout.strip()).resolve() == path.resolve()


def _is_linked_worktree(path: Path) -> bool:
    dirs = _git(path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").stdout.split("\n")
    return Path(dirs[0]).resolve() != Path(dirs[1]).resolve()


def discover_projects(root: Path) -> list[Project]:
    """A Project is a directory directly under the Root that is a git repository with a remote."""
    projects = []
    for path in sorted(p for p in root.iterdir() if p.is_dir()):
        if not _is_repo_root(path):
            log.warning("Ignoring %s: not a git repository", path)
        elif _is_linked_worktree(path):
            log.warning("Ignoring %s: linked worktree of another repository", path)
        elif not _git(path, "remote").stdout.strip():
            log.warning("Ignoring %s: git repository without a remote", path)
        else:
            projects.append(Project(name=path.name, path=path))
    log.info("Discovered %d project(s) in %s: %s", len(projects), root, ", ".join(p.name for p in projects) or "-")
    return projects
