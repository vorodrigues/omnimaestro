"""Local, disposable SQLite index of Projects, Plans and cards; fully rebuildable from the vault files."""

import hashlib
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path

from omnimaestro.vault import PlanVault, VaultError, _read_card

log = logging.getLogger(__name__)

SCHEMA_VERSION = 4
SCHEMA = """
CREATE TABLE projects (name TEXT PRIMARY KEY);
CREATE TABLE plans (
    project TEXT NOT NULL, number INTEGER NOT NULL, id TEXT NOT NULL, slug TEXT NOT NULL, path TEXT NOT NULL,
    stage TEXT NOT NULL,
    spec_status TEXT NOT NULL, spec_session_id TEXT, spec_updated_at TEXT NOT NULL,
    plan_status TEXT, plan_session_id TEXT, plan_updated_at TEXT,
    title TEXT, spec_attention TEXT NOT NULL, plan_attention TEXT, owed INTEGER NOT NULL,
    revision INTEGER NOT NULL, revisions TEXT NOT NULL,
    PRIMARY KEY (project, number)
);
CREATE TABLE cards (
    project TEXT NOT NULL, plan_number INTEGER NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, path TEXT NOT NULL,
    "column" TEXT NOT NULL, attention TEXT NOT NULL, depends_on TEXT NOT NULL, iteration INTEGER NOT NULL,
    branch TEXT, generator_session_id TEXT, evaluator_session_ids TEXT NOT NULL, updated_at TEXT NOT NULL,
    awaiting_slot INTEGER NOT NULL, interrupt_owed INTEGER NOT NULL, owed INTEGER NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY (project, plan_number, id)
);
"""
JSON_COLUMNS = ("depends_on", "evaluator_session_ids", "revisions")


def default_index_path(root: Path) -> Path:
    """Per-user state dir (outside every Project and the Root), one index per Root."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "omnimaestro" / f"index-{hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]}.sqlite"


class Index:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # Vault files that could not be read (path -> error), skipped by the index and shown to the user.
        self.errors: dict[str, str] = {}
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # A cache with another schema is simply recreated.
        if self._conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            with self._conn:
                for table in ("projects", "plans", "cards"):
                    self._conn.execute(f"DROP TABLE IF EXISTS {table}")
                self._conn.executescript(SCHEMA)
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self._conn.close()

    def rebuild(self, plans: Mapping[str, Iterable[Path]]) -> None:
        """Replace the whole index with what the files say. `plans`: Project name -> its Plan directories."""
        with self._lock, self._conn:
            for table in ("projects", "plans", "cards"):
                self._conn.execute(f"DELETE FROM {table}")
            self.errors.clear()
            for project, plan_paths in plans.items():
                self._conn.execute("INSERT INTO projects VALUES (?)", (project,))
                for plan_path in plan_paths:
                    self._load_plan(project, plan_path)

    def refresh_plan(self, project: str, plan_path: Path) -> None:
        """Re-read one Plan from its files; a Plan directory that no longer exists is dropped."""
        with self._lock, self._conn:
            self._conn.execute("INSERT OR IGNORE INTO projects VALUES (?)", (project,))
            self._load_plan(project, plan_path)

    def _load_plan(self, project: str, plan_path: Path) -> None:
        plan = PlanVault(plan_path, project)
        self._conn.execute("DELETE FROM plans WHERE project = ? AND number = ?", (project, plan.number))
        self._conn.execute("DELETE FROM cards WHERE project = ? AND plan_number = ?", (project, plan.number))
        for known in [p for p in self.errors if p == str(plan_path) or p.startswith(f"{plan_path}/")]:
            del self.errors[known]
        if not plan.spec_path.is_file():
            return
        try:  # one unreadable file never takes the rest of the index down
            spec, doc, stage, revisions = plan.read_spec(), plan.read_plan(), plan.stage(), plan.revisions()
        except VaultError as error:
            self._skip(str(plan_path), error)
            return
        self._conn.execute(
            "INSERT INTO plans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (project, plan.number, plan.id, plan.slug, str(plan.path), stage,
             spec.status, spec.session_id, spec.updated_at,
             doc and doc.status, doc and doc.session_id, doc and doc.updated_at,
             spec.title, spec.attention, doc and doc.attention,
             int(any(d is not None and bool(d.owed) for d in (spec, doc))), revisions[-1], json.dumps(revisions)),
        )
        for card_path in sorted(plan.cards_dir.glob("CARD-*.md")) if plan.cards_dir.is_dir() else []:
            try:
                card = _read_card(card_path)
            except VaultError as error:
                self._skip(str(card_path), error)
                continue
            self._conn.execute(
                "INSERT INTO cards VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project, plan.number, card.id, card.title, str(card_path), card.column, card.attention, json.dumps(card.depends_on),
                 card.iteration, card.branch, card.generator_session_id, json.dumps(card.evaluator_session_ids), card.updated_at,
                 int(card.awaiting_slot), int(any(e.type == "interrupt" for e in card.owed)), int(bool(card.owed)), card.revision),
            )

    def _skip(self, path: str, error: Exception) -> None:
        log.warning("Index: skipping %s: %s", path, error)
        self.errors[path] = str(error)

    def _query(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            rows = [dict(row) for row in self._conn.execute(sql, args)]
        for row in rows:
            for column in JSON_COLUMNS:
                if column in row:
                    row[column] = json.loads(row[column])
        return rows

    def projects(self) -> list[str]:
        return [row["name"] for row in self._query("SELECT name FROM projects ORDER BY name")]

    def plans(self, project: str | None = None) -> list[dict]:
        if project is None:
            return self._query("SELECT * FROM plans ORDER BY project, number")
        return self._query("SELECT * FROM plans WHERE project = ? ORDER BY number", (project,))

    def cards(self, project: str | None = None, plan_number: int | None = None) -> list[dict]:
        sql, args = "SELECT * FROM cards WHERE 1 = 1", []
        if project is not None:
            sql, args = sql + " AND project = ?", [*args, project]
        if plan_number is not None:
            sql, args = sql + " AND plan_number = ?", [*args, plan_number]
        return self._query(sql + " ORDER BY project, plan_number, id", tuple(args))
