"""The board query of the UI API: filters, active window and card states, read from crafted vault files (no engine)."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import git
from omnimaestro.app import create_app
from omnimaestro.cli import parse_config
from omnimaestro.projects import discover_projects
from omnimaestro.vault import Card, Document, HeldAnswer, LogEntry, PlanVault, _render_card, _write_document, slugify

QUESTION = {"session_id": "gen-1", "elicitation_id": "elicit_1", "params": {"message": "Claude has a question", "ask_user_question": {
    "questions": [{"question": "Qual catálogo?", "header": "Catalog", "multiSelect": False, "options": [{"label": "main"}]}]}}}


def ago(**delta) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat(timespec="milliseconds")


def spec(updated_at: str, status: str = "approved", **fields) -> Document:
    return Document(status, "spec-session", updated_at, "# SPEC\n", title=fields.pop("title", "A Plan"), **fields)


def write_plan(project: Path, number: int, slug: str, spec_doc: Document, plan_doc: Document | None = None, cards=()) -> PlanVault:
    vault = PlanVault.at(project, number, slug, project.name)
    vault.path.mkdir(parents=True)
    _write_document(vault.spec_path, spec_doc)
    if plan_doc is not None:
        _write_document(vault.plan_path, plan_doc)
    if cards:
        vault.cards_dir.mkdir()
    for card in cards:
        (vault.cards_dir / f"{card.id}-{slugify(card.title)}.md").write_text(_render_card(card))
    return vault


def new_project(root: Path, name: str) -> Path:
    git("init", "--bare", str(root.parent / f"{name}.git"))
    git("init", str(root / name))
    git("-C", str(root / name), "remote", "add", "origin", str(root.parent / f"{name}.git"))
    return root / name


def client(root: Path) -> TestClient:
    return TestClient(create_app(parse_config(["--root", str(root)]), discover_projects(root)))


def board(http: TestClient, **params) -> dict:
    response = http.get("/api/board", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def shape(data: dict) -> dict:
    """Project -> Plan number -> item ids, as the board returns them."""
    return {p["name"]: {plan["number"]: [i["id"] for i in plan["items"]] for plan in p["plans"]} for p in data["projects"]}


@pytest.fixture
def filtered_root(root: Path) -> Path:
    """`with-remote`: PLAN-001 with an active SPEC (2h) and CARD-01 (30 min), an old PLAN (3 days) and CARD-02 (5 days);
    PLAN-002 with an old SPEC only (3 days); PLAN-003 being rejected (active). `beta`: PLAN-001 10 days old."""
    alpha = root / "with-remote"
    write_plan(alpha, 1, "ingestao", spec(ago(hours=2)), Document("approved", "plan-session", ago(days=3), "# PLAN\n"), [
        Card("CARD-01", "Bronze", column="executing", updated_at=ago(minutes=30), generator_session_id="gen-1"),
        Card("CARD-02", "Silver", updated_at=ago(days=5)),
    ])
    write_plan(alpha, 2, "relatorios", spec(ago(days=3), status="under_review"))
    rejecting = write_plan(alpha, 3, "descartado", spec(ago(minutes=5), status="under_development"))
    (rejecting.path / "REJECTING").write_text("")
    write_plan(new_project(root, "beta"), 1, "antigo", spec(ago(days=10)))
    return root


def test_active_filters_name_number_and_window_return_exactly_the_expected_items(filtered_root):
    http = client(filtered_root)

    default = board(http)
    assert default["window"] == "1d"
    assert shape(default) == {"with-remote": {1: ["SPEC", "CARD-01"]}}  # Active everywhere, window 1 day
    assert default == board(http, window="1d", active_projects=True, active_plans=True, active_cards=True) | {"now": default["now"]}

    assert shape(board(http, active_cards=False)) == {"with-remote": {1: ["SPEC", "PLAN", "CARD-01", "CARD-02"]}}
    assert shape(board(http, active_plans=False)) == {"with-remote": {1: ["SPEC", "CARD-01"], 2: []}}
    assert shape(board(http, active_plans=False, active_cards=False)) == {"with-remote": {1: ["SPEC", "PLAN", "CARD-01", "CARD-02"], 2: ["SPEC"]}}
    assert shape(board(http, active_projects=False)) == {"beta": {}, "with-remote": {1: ["SPEC", "CARD-01"]}}
    everything = board(http, active_projects=False, active_plans=False, active_cards=False)
    assert shape(everything) == {"beta": {1: ["SPEC"]}, "with-remote": {1: ["SPEC", "PLAN", "CARD-01", "CARD-02"], 2: ["SPEC"]}}
    assert [(p["name"], p["active"]) for p in everything["projects"]] == [("beta", False), ("with-remote", True)]

    # The window: hours or days.
    assert shape(board(http, window="1h")) == {"with-remote": {1: ["CARD-01"]}}
    assert shape(board(http, window="4d")) == {"with-remote": {1: ["SPEC", "PLAN", "CARD-01"], 2: ["SPEC"]}}
    assert shape(board(http, window="96 hours")) == shape(board(http, window="4d"))
    assert shape(board(http, window="11d")) == {"beta": {1: ["SPEC"]}, "with-remote": {1: ["SPEC", "PLAN", "CARD-01", "CARD-02"], 2: ["SPEC"]}}

    # By name (part of it, any case) and by number, alone or with Active.
    assert shape(board(http, project="BET")) == {}  # beta is not active
    assert shape(board(http, project="BET", active_projects=False)) == {"beta": {}}
    assert shape(board(http, project="bet", active_projects=False, active_plans=False)) == {"beta": {1: []}}
    assert shape(board(http, plan="2")) == {"with-remote": {}}  # PLAN-002 is not active
    assert shape(board(http, plan="PLAN-002", active_plans=False)) == {"with-remote": {2: []}}
    assert shape(board(http, plan="1", active_projects=False, active_plans=False, active_cards=False)) == {
        "beta": {1: ["SPEC"]}, "with-remote": {1: ["SPEC", "PLAN", "CARD-01", "CARD-02"]},
    }
    assert shape(board(http, project="with", plan="001")) == {"with-remote": {1: ["SPEC", "CARD-01"]}}

    for invalid in ({"window": "0d"}, {"window": "1 week"}, {"plan": "abc"}):
        assert http.get("/api/board", params=invalid).status_code == 422


def test_the_board_shows_review_highlights_blocked_plans_questions_held_answers_and_unreadable_files(root):
    alpha = root / "with-remote"
    held = HeldAnswer("spec-session", "elicit_0", "Qual catálogo?", {"Qual catálogo?": "main"}, "accept", ago(minutes=1))
    write_plan(alpha, 1, "revisao", spec(ago(minutes=3), status="under_development", held_answers=[held]),
               Document("under_development", "plan-session", ago(minutes=2), "", attention="blocked", blocked_reason="The planner never submitted a valid PLAN"))
    seen = ago(minutes=8)
    write_plan(alpha, 2, "execucao", spec(ago(minutes=9)), Document("under_review", "plan-session-2", seen, "# PLAN\n"))
    vault = write_plan(alpha, 3, "cards", spec(ago(hours=1)), Document("approved", "p3", ago(hours=1), "# PLAN\n"), [
        Card("CARD-01", "Question", column="executing", attention="question", question=QUESTION, updated_at=ago(minutes=1), generator_session_id="gen-1"),
        Card("CARD-02", "Retried", column="backlog", awaiting_slot=True, updated_at=ago(minutes=1)),
        Card("CARD-03", "Blocked", column="reviewing", attention="blocked", iteration=3, updated_at=ago(minutes=1), generator_session_id="gen-3",
             evaluator_session_ids=["eval-1"], review_start=0, alerts=["The session gen-3 never stopped; it was orphaned."],
             log=[LogEntry(3, "evaluator", "C1 failed", "rejected"), LogEntry(3, "blocked", "3 iterations without approval")]),
    ])
    (vault.cards_dir / "CARD-04-broken.md").write_text("---\nid: CARD-04\ncolumn: sideways\n---\n# CARD-04: Broken\n")
    data = board(client(root))
    plans = {plan["number"]: {item["id"]: item for item in plan["items"]} for plan in data["projects"][0]["plans"]}

    first = plans[1]
    assert (first["SPEC"]["awaiting_slot"], first["SPEC"]["attention"], first["SPEC"]["highlight"]) == (True, "none", False)
    assert first["SPEC"]["held_answers"] == [{"elicitation_id": "elicit_0", "question": "Qual catálogo?", "answered_at": held.answered_at}]
    assert (first["PLAN"]["attention"], first["PLAN"]["highlight"], first["PLAN"]["blocked_reason"]) == ("blocked", True, "The planner never submitted a valid PLAN")
    second = plans[2]
    assert (second["PLAN"]["status"], second["PLAN"]["highlight"], second["SPEC"]["highlight"]) == ("under_review", True, False)
    assert second["PLAN"]["updated_at"] == seen  # the version Approve and Regenerate send back
    assert (second["PLAN"]["column"], second["PLAN"]["session_id"], second["PLAN"]["role"]) == ("planning", "plan-session-2", "planner")
    assert second["PLAN"]["omnigent_url"] == "http://localhost:6767/c/plan-session-2"
    assert second["PLAN"]["link"] == "/?project=with-remote&plan=002&card=PLAN"

    cards = plans[3]
    assert list(cards) == ["SPEC", "PLAN", "CARD-01", "CARD-02", "CARD-03"]  # the unreadable CARD-04 is listed apart
    assert (cards["CARD-01"]["attention"], cards["CARD-01"]["highlight"], cards["CARD-01"]["questions"]) == ("question", True, [QUESTION])
    assert (cards["CARD-01"]["session_id"], cards["CARD-01"]["role"]) == ("gen-1", "generator")
    assert (cards["CARD-02"]["awaiting_slot"], cards["CARD-02"]["highlight"], cards["CARD-02"]["session_id"]) == (True, False, None)
    blocked = cards["CARD-03"]
    assert (blocked["attention"], blocked["blocked_reason"], blocked["iteration"], blocked["column"]) == ("blocked", "3 iterations without approval", 3, "reviewing")
    assert (blocked["session_id"], blocked["role"], blocked["session_ids"]) == ("eval-1", "evaluator", ["gen-3", "eval-1"])
    assert (blocked["alerts"], cards["CARD-01"]["alerts"], cards["SPEC"]["alerts"]) == (["The session gen-3 never stopped; it was orphaned."], [], [])
    assert [e["path"] for e in data["errors"]] == [str(vault.cards_dir / "CARD-04-broken.md")]
    assert data["agents"] == {"in_use": None, "max": 8}  # no engine in this app


def test_the_detail_of_a_card_has_its_document_or_its_tasks_criteria_and_log(root):
    from plan_samples import VALID_PLAN
    from omnimaestro.vault import _cards_from_plan

    alpha = root / "with-remote"
    [card, *_] = _cards_from_plan(VALID_PLAN, ago(minutes=1))
    card.log = [LogEntry(1, "generator", "Did it")]
    write_plan(alpha, 1, "detalhe", spec(ago(minutes=1), description="Initial description"), Document("approved", "p", ago(minutes=1), VALID_PLAN), [card])
    http = client(root)

    spec_detail = http.get("/api/projects/with-remote/plans/1/cards/SPEC").json()
    assert (spec_detail["body"], spec_detail["description"], spec_detail["status"]) == ("# SPEC\n", "Initial description", "approved")
    card_detail = http.get(f"/api/projects/with-remote/plans/1/cards/{card.id}").json()
    assert [t["id"] for t in card_detail["tasks"]] == [t.id for t in card.tasks]
    assert [c["id"] for c in card_detail["criteria"]] == [c.id for c in card.criteria]
    assert card_detail["log"] == [{"iteration": 1, "kind": "generator", "text": "Did it", "verdict": None}]
    for missing in ("/api/projects/nope/plans/1/cards/SPEC", "/api/projects/with-remote/plans/9/cards/SPEC",
                    "/api/projects/with-remote/plans/1/cards/CARD-77", "/api/projects/with-remote/plans/1/cards/other"):
        assert http.get(missing).status_code == 404, missing


def test_without_an_engine_the_board_is_served_and_the_actions_are_unavailable(root):
    http = client(root)
    assert http.get("/api/board").status_code == 200
    response = http.post("/api/projects/with-remote/plans", json={"title": "T", "description": "D"})
    assert response.status_code == 503 and "engine is not running" in response.json()["detail"]
    assert http.post("/api/projects/nope/plans", json={"title": "T", "description": "D"}).status_code == 404


def test_an_existing_plan_without_revisions_nor_card_revision_reads_as_revision_1(root):
    from plan_samples import VALID_PLAN
    from omnimaestro.vault import _cards_from_plan

    alpha = root / "with-remote"
    cards = _cards_from_plan(VALID_PLAN, ago(minutes=1))
    vault = write_plan(alpha, 1, "antigo", spec(ago(minutes=1), description="Old"), Document("approved", "p", ago(minutes=1), VALID_PLAN), cards)
    files = {p.name: p.read_text() for p in [vault.spec_path, vault.plan_path, *vault.cards_dir.iterdir()]}
    assert not any("revision" in text for text in files.values())  # as written before revisions existed
    http = client(root)

    [row] = board(http, active_plans="false")["projects"][0]["plans"]
    assert (row["stage"], row["title"], row["description"], row["revision"]) == ("execution", "A Plan", "Old", 1)
    assert [(r["revision"], r["spec"]["status"], r["plan"]["status"]) for r in row["revisions"]] == [(1, "approved", "approved")]
    assert [(i["id"], i["revision"]) for i in row["items"]] == [("SPEC", 1), ("PLAN", 1), ("CARD-01", 1), ("CARD-02", 1), ("CARD-03", 1)]
    index = http.app.state.registry.index
    assert [(p["revision"], p["revisions"]) for p in index.plans()] == [(1, [1])] and {c["revision"] for c in index.cards()} == {1}
    assert (vault.revisions(), vault.spec_path.name, vault.plan_path.name, vault.cards_created()) == ([1], "SPEC.md", "PLAN.md", True)
    vault.update_card("CARD-01", lambda c: setattr(c, "column", "executing"))  # a write keeps the file free of the field
    assert "revision" not in vault.card_path("CARD-01").read_text()
