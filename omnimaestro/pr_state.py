"""History of each Plan's pull request (SPEC-3-1 "Histórico do PR"): one record per published revision (revision, PR
URL, publication date, state `open`, `merged` or `closed`, and the merge refusals, oldest first), from which the Plan's
PR state is derived (SPEC-3-1 "Estado do PR").

One JSON file per Plan in the per-user state dir, outside every vault and repository: it survives a restart and is
never committed. A Plan published before SPEC-3-1 (its `PR.md`, and the SPEC-3 file `{state, refusal}` or none) reads
as the record of revision 1; it is rewritten in the current format only at its next write.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from omnimaestro.vault import now

if TYPE_CHECKING:
    from omnimaestro.vault import PlanVault

STATES = ("open", "merged", "closed")


def default_pr_states_dir(root: Path) -> Path:
    """Per-user state dir (outside every Project and the Root), one dir per Root."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "omnimaestro" / "pull-requests" / hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]


def pull_request_view(records: list[dict], revision: int) -> dict:
    """The Plan's PR as shown, from its latest record: `state` (None without a record, `open`, `refused` = open with a
    refusal, `merged` or `closed`), `url`, `refusal` (the last one, while `refused`) and `current` (the latest record is
    the latest revision's; False while a revision r >= 2 is in progress: the previous record shows as `open`)."""
    if not records:
        return {"state": None, "url": None, "refusal": None, "current": False}
    latest = records[-1]
    if latest["revision"] < revision:
        return {"state": "open", "url": latest["url"], "refusal": None, "current": False}
    refused = latest["state"] == "open" and bool(latest["refusals"])
    return {
        "state": "refused" if refused else latest["state"], "url": latest["url"],
        "refusal": latest["refusals"][-1] if refused else None, "current": True,
    }


class PullRequestStates:
    """`<directory>/<project>/PLAN-<nnn>.json` = {"records": [{revision, url, published_at, state, refusals: [...]}]}."""

    def __init__(self, directory: Path):
        self.directory = directory

    def _path(self, project: str, number: int) -> Path:
        return self.directory / project / f"PLAN-{number:03d}.json"

    def history(self, vault: PlanVault) -> list[dict]:
        """The records, oldest first; [] for a Plan never published."""
        path = self._path(vault.project, vault.number)
        stored = json.loads(path.read_text()) if path.is_file() else {}
        if "records" in stored:
            return stored["records"]
        legacy = vault.legacy_pull_request()  # SPEC-3: PR.md, and {state, refusal} here
        if legacy is None:
            return []
        refusal = stored.get("refusal")
        # The older engine pushed every completed revision to the same PR: it is the latest one with all its cards Done.
        cards = vault.list_cards(strict=False)
        revision = max((r for r in vault.revisions() if (own := [c for c in cards if c.revision == r]) and all(c.column == "done" for c in own)), default=1)
        return [{
            "revision": revision, "url": legacy["url"], "published_at": legacy.get("published_at"), "state": stored.get("state", "open"),
            "refusals": [refusal] if refusal else [],
        }]

    def _write(self, vault: PlanVault, records: list[dict]) -> None:
        path = self._path(vault.project, vault.number)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, suffix=".tmp", delete=False) as handle:
            json.dump({"records": records}, handle, ensure_ascii=False, indent=2)
        Path(handle.name).replace(path)

    def record_publication(self, vault: PlanVault, revision: int, url: str, previous: str | None = None) -> bool:
        """The record of `revision` (no refusals), with the previous record's state set to `previous` (`merged` or
        `closed` on GitHub), in one write. False when `revision` already has its record (nothing changes)."""
        records = self.history(vault)
        if any(record["revision"] == revision for record in records):
            return False
        if previous is not None:
            if previous not in STATES:
                raise ValueError(f"unknown pull request state {previous!r}")
            records[-1]["state"] = previous
        records.append({"revision": revision, "url": url, "published_at": now(), "state": "open", "refusals": []})
        self._write(vault, records)
        return True

    def _latest(self, records: list[dict], url: str) -> dict:
        record = next((record for record in reversed(records) if record["url"] == url), None)
        if record is None:
            raise ValueError(f"no pull request record for {url}")
        return record

    def record_state(self, vault: PlanVault, url: str, state: str) -> bool:
        """`state` on the latest record of `url`; False when it already had it (nothing written)."""
        if state not in STATES:
            raise ValueError(f"unknown pull request state {state!r}")
        records = self.history(vault)
        record = self._latest(records, url)
        if record["state"] == state:
            return False
        record["state"] = state
        self._write(vault, records)
        return True

    def record_refusal(self, vault: PlanVault, url: str, refusal: dict) -> dict:
        """Append a merge refusal, dated, to the latest record of `url`; returns it as stored."""
        records = self.history(vault)
        stored = {**refusal, "refused_at": now()}
        self._latest(records, url)["refusals"].append(stored)
        self._write(vault, records)
        return stored

    def forget(self, project: str, number: int) -> None:
        """A rejected Plan: its number may be allocated again."""
        self._path(project, number).unlink(missing_ok=True)
