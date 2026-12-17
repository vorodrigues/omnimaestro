"""First message of each agent, assembled deterministically from the vault."""

from pathlib import Path

import pytest

from plan_samples import VALID_PLAN
from omnimaestro.agent_context import evaluator_message, generator_message, planner_message, specifier_message
from omnimaestro.plan_parser import parse_plan
from omnimaestro.projects import Project
from omnimaestro.vault import HeldAnswer, LogEntry, OwedEffect, PlanVault, init_project_vault

SPEC_BODY = "# SPEC — Board\n\n## Objetivo\n\nUm board kanban.\n"
GENERATOR_SESSION = "gen-session-7f3a"
GENERATOR_FINAL = "GENERATOR FINAL MESSAGE: criei src/board.py e rodei pytest"


@pytest.fixture
def project(root) -> Project:
    path = root / "with-remote"
    vault = init_project_vault(path, versioning=False)
    (vault / "guidelines" / "CODING.md").write_text("Keep it simple.\n")
    (vault / "wikis" / "notes").mkdir()
    (vault / "wikis" / "notes" / "api.md").write_text("The API answers 200.\n")
    (vault / "wikis" / "diagram.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    (vault / "wikis" / ".obsidian").mkdir()
    (vault / "wikis" / ".obsidian" / "app.json").write_text("{}")
    return Project("with-remote", path)


@pytest.fixture
def plan(project) -> PlanVault:
    plan = PlanVault.at(project.path, 1, "board", project.name)
    plan.create(session_id="spec-session")
    plan.write_spec(body=SPEC_BODY, status="approved")
    plan.write_plan(body=VALID_PLAN, status="approved", session_id="plan-session")
    plan.create_cards()
    return plan


def run_generator_iteration(plan: PlanVault) -> None:
    """What the generator session leaves on the card: session id, checked tasks, its summary, a rejected criterion."""

    def mutate(card):
        card.column, card.generator_session_id, card.evaluator_session_ids = "reviewing", GENERATOR_SESSION, ["eval-session-1"]
        for task in card.tasks:
            task.done = True

    plan.update_card("CARD-02", mutate)
    plan.add_log_entry("CARD-02", LogEntry(0, "generator", GENERATOR_FINAL))
    plan.set_criterion("CARD-02", "C1", "failed", "OLD EVALUATION EVIDENCE")
    plan.add_log_entry("CARD-02", LogEntry(0, "evaluator", "OLD EVALUATION SUMMARY", "rejected"))


def test_evaluator_gets_spec_patterns_and_card_and_nothing_from_the_generator(project, plan, tmp_path):
    run_generator_iteration(plan)
    workspace = tmp_path / "card-worktree"
    message = evaluator_message(project, plan, "CARD-02", workspace)

    # SPEC, Patterns and the card definition (title, description, tasks, criteria, references).
    assert "<file path=\"SPEC.md\">\n" + SPEC_BODY.strip() + "\n</file>" in message
    assert "## PLAN Patterns\n\n" + parse_plan(VALID_PLAN).patterns in message
    card = plan.read_card("CARD-02")
    for text in [f"# CARD-02: {card.title}", "- T1: Expor a API", "- C1: A API responde 200", "- C2: Verificação manual:\n  - `GET /` responde;"]:
        assert text in message, text
    # Guidelines and wikis of the main checkout, hidden files skipped, binaries by path.
    assert "<file path=\".omnimaestro/guidelines/CODING.md\">\nKeep it simple.\n</file>" in message
    assert "<file path=\".omnimaestro/wikis/notes/api.md\">\nThe API answers 200.\n</file>" in message
    assert ".omnimaestro/wikis/diagram.png: not a text file" in message
    assert ".obsidian" not in message
    # The ids and paths it needs.
    for text in ["- Card: CARD-02", "- Success criterion ids: C1, C2", f"- Workspace (your current directory): {workspace}", "- Plan branch: omnimaestro/plan-001"]:
        assert text in message, text

    # Nothing from the generator session, nor from earlier evaluations.
    for leaked in [GENERATOR_FINAL, GENERATOR_SESSION, "OLD EVALUATION EVIDENCE", "OLD EVALUATION SUMMARY", "eval-session-1", "[x]", "Iteration Log"]:
        assert leaked not in message, leaked


def test_generator_gets_spec_patterns_and_its_card_file(project, plan, tmp_path):
    message = generator_message(project, plan, "CARD-02", tmp_path)
    assert SPEC_BODY.strip() in message
    assert parse_plan(VALID_PLAN).patterns in message
    assert plan.card_path("CARD-02").read_text().strip() in message
    for text in ["- Card: CARD-02", "- Task ids: T1", "- Success criterion ids: C1, C2", "- Card branch (checked out in the workspace): omnimaestro/plan-001-card-02", "Keep it simple."]:
        assert text in message, text
    # Other cards are not part of its context.
    assert "CARD-03: UI" not in message.split("## Card\n")[1]


def test_specifier_and_planner_messages(project, tmp_path):
    plan = PlanVault.at(project.path, 2, "export", project.name)
    plan.create()
    specifier = specifier_message(project, plan, tmp_path, "Export", "Exportar o board em CSV.")
    for text in ["# Omnimaestro SPECIFIER assignment", "- Plan: PLAN-002", "## Plan title\n\nExport", "## Initial description\n\nExportar o board em CSV.", "Keep it simple.", "The API answers 200."]:
        assert text in specifier, text

    plan.write_spec(body=SPEC_BODY, status="approved")
    planner = planner_message(project, plan, tmp_path)
    for text in ["# Omnimaestro PLANNER assignment", SPEC_BODY.strip(), "Keep it simple."]:
        assert text in planner, text


def test_specifier_and_planner_messages_carry_no_vault_path_nor_control_field(project, tmp_path):
    plan = PlanVault.at(project.path, 3, "control", project.name)
    plan.create(session_id="spec-session", title="Control")
    specifier = specifier_message(project, plan, tmp_path, "Control", "Something.")
    plan.write_spec(
        body=SPEC_BODY, gen=3, attention="question", question={"session_id": "spec-session", "elicitation_id": "elicit_secret", "params": {}},
        owed=[OwedEffect("message", "0123456789abcdef0123456789abcdef", 3, {"session_id": "spec-session", "text": "OWED TEXT"})],
        held_answers=[HeldAnswer("spec-session", "elicit_held", "Held question?", {"Held question?": "HELD ANSWER"})],
    )
    plan.write_spec(status="approved")
    planner = planner_message(project, plan, tmp_path)
    assert SPEC_BODY.strip() in planner
    for message in (specifier, planner):
        for leaked in (str(plan.path), ".omnimaestro/plans", "owed", "held_answers", "gen:", "attention", "OWED TEXT", "HELD ANSWER", "elicit_secret", "elicit_held"):
            assert leaked not in message, leaked


def test_messages_are_deterministic(project, plan, tmp_path):
    assert evaluator_message(project, plan, "CARD-01", tmp_path) == evaluator_message(project, plan, "CARD-01", tmp_path)
    assert generator_message(project, plan, "CARD-01", tmp_path) == generator_message(project, plan, "CARD-01", tmp_path)


def test_a_project_without_guidelines_or_wikis(root, tmp_path):
    project = Project("with-remote", root / "with-remote")
    plan = PlanVault.at(project.path, 1, "x", project.name)
    plan.create()
    message = specifier_message(project, plan, tmp_path, "T", "D")
    assert "## Guidelines\n\nFrom " in message and "(none)" in message
