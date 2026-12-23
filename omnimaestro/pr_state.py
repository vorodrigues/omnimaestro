"""Local state of each Plan's pull request (SPEC-3 "Estado do PR"): `open`, `merged` or `closed`, and the last merge
refusal with the PR feedback.

One JSON file per Plan in the per-user state dir, outside every vault and repository: it survives a restart and is
never committed. A published Plan without a file is `open`.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

STATES = ("open", "merged", "closed")


def default_pr_states_dir(root: Path) -> Path:
    """Per-user state dir (outside every Project and the Root), one dir per Root."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "omnimaestro" / "pull-requests" / hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]


class PullRequestStates:
    """`<directory>/<project>/PLAN-<nnn>.json` = {"state": open | merged | closed, "refusal": {...} | null}."""

    def __init__(self, directory: Path):
        self.directory = directory

    def _path(self, project: str, number: int) -> Path:
        return self.directory / project / f"PLAN-{number:03d}.json"

    def read(self, project: str, number: int) -> dict:
        path = self._path(project, number)
        record = json.loads(path.read_text()) if path.is_file() else {}
        return {"state": record.get("state", "open"), "refusal": record.get("refusal")}

    def record(self, project: str, number: int, state: str, refusal: dict | None) -> None:
        if state not in STATES:
            raise ValueError(f"unknown pull request state {state!r}")
        path = self._path(project, number)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, suffix=".tmp", delete=False) as handle:
            json.dump({"state": state, "refusal": refusal}, handle, ensure_ascii=False, indent=2)
        Path(handle.name).replace(path)

    def forget(self, project: str, number: int) -> None:
        """A rejected Plan: its number may be allocated again."""
        self._path(project, number).unlink(missing_ok=True)
