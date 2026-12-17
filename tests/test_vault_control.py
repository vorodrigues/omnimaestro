"""Engine control fields of the vault (`gen`, owed effects, held answers, a blocked PLAN): round trip, rules, hidden from agents."""

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from plan_samples import VALID_PLAN
from omnimaestro.agent_context import evaluator_message, generator_message, planner_message
from omnimaestro.projects import Project
from omnimaestro.vault import HIDDEN_FROM_AGENTS, HeldAnswer, OwedEffect, PlanVault, VaultError, agent_view, init_project_vault

SPEC_BODY = "# SPEC\n\nWhat to build.\n"
STABLE_ID = "0123456789abcdef0123456789abcdef"
QUESTION = "Which catalog?\nOptions: main, dev"
EFFECTS = [
    OwedEffect("email", "email-7c1d", 4, {"kind": "card_blocked"}),
    OwedEffect("commit", "commit-2b9e", 4, {"transition": "card_blocked"}),
    OwedEffect("interrupt", "interrupt-5a0f", 4, {"session_id": "gen-1"}),
    OwedEffect("message", STABLE_ID, 3, {"session_id": "gen-1", "text": "Fix C2.\n\nThen submit again."}),
    OwedEffect("publish", "publish-91aa", 4),
]
HELD = [
    HeldAnswer("gen-1", "elicit_claude_1", QUESTION, {"Which catalog?": "main"}, "accept", "2026-12-17T10:00:00+00:00"),
    HeldAnswer("gen-1", "elicit_claude_2", "Allow Bash(rm -rf build)?", None, "decline", "2026-12-17T10:01:00+00:00"),
]
NEW_FIELDS = ("gen", "owed", "held_answers", "blocked_reason")


@pytest.fixture
def project(root) -> Project:
    path = root / "with-remote"
    init_project_vault(path, versioning=False)
    return Project("with-remote", path)


@pytest.fixture
def plan(project) -> PlanVault:
    plan = PlanVault.at(project.path, 1, "board", project.name)
    plan.create(session_id="spec-session", title="Board")
    plan.write_spec(body=SPEC_BODY, status="approved")
    plan.write_plan(body=VALID_PLAN, status="approved", session_id="plan-session")
    plan.create_cards()
    return plan


def frontmatter(path: Path) -> dict:
    return yaml.safe_load(path.read_text().split("---\n")[1])


def with_control(card):
    card.gen, card.owed, card.held_answers = 7, list(EFFECTS), list(HELD)


def test_card_control_fields_round_trip_and_stay_out_of_the_agent_views(plan, project):
    written = plan.update_card("CARD-01", with_control)
    back = plan.read_card("CARD-01")
    assert back == written and (back.gen, back.owed, back.held_answers) == (7, EFFECTS, HELD)
    assert {"gen", "owed", "held_answers"} <= set(frontmatter(plan.card_path("CARD-01")))

    view = agent_view(plan.card_path("CARD-01"))
    assert not set(frontmatter_of(view)) & set(NEW_FIELDS)
    messages = [generator_message(project, plan, "CARD-01", project.path), evaluator_message(project, plan, "CARD-01", project.path)]
    for text in [view, *messages]:
        for leaked in ["email-7c1d", STABLE_ID, "elicit_claude_1", "Fix C2.", "gen: 7", "owed", "held_answers"]:
            assert leaked not in text


def frontmatter_of(text: str) -> dict:
    return yaml.safe_load(text.split("---\n")[1])


def test_plan_document_control_fields_and_blocked_attention_round_trip_and_stay_hidden(project):
    plan = PlanVault.at(project.path, 2, "blocked", project.name)
    plan.create(session_id="spec-session")
    plan.write_spec(body=SPEC_BODY, status="approved")
    reason = "The planner ended 3 turns without a valid plan_submit."
    written = plan.write_plan(
        body="draft", session_id="plan-session", gen=5, owed=EFFECTS[:2], held_answers=HELD[:1], attention="blocked", blocked_reason=reason,
    )
    back = plan.read_plan()
    assert back == written and (back.gen, back.owed, back.held_answers, back.attention, back.blocked_reason) == (5, EFFECTS[:2], HELD[:1], "blocked", reason)
    assert frontmatter(plan.plan_path)["attention"] == "blocked" and frontmatter(plan.plan_path)["blocked_reason"] == reason

    # A question asked or cleared meanwhile never unblocks it.
    plan.write_plan(question={"session_id": "plan-session", "elicitation_id": "e9", "params": {}})
    plan.write_plan(question=None)
    assert (plan.read_plan().attention, plan.read_plan().blocked_reason) == ("blocked", reason)

    plan.write_plan(question={"session_id": "plan-session", "elicitation_id": "e9", "params": {"message": "Which DB?"}})
    view = agent_view(plan.plan_path)
    assert not set(frontmatter_of(view)) & {*NEW_FIELDS, "attention", "question"}
    for leaked in (reason, "blocked", "Which DB?", "e9"):
        assert leaked not in view
    assert "blocked_reason" not in planner_message(Project(project.name, project.path), plan, project.path)


def test_spec_document_control_fields_round_trip_and_stay_hidden(project):
    plan = PlanVault.at(project.path, 3, "spec", project.name)
    plan.create(session_id="spec-session")
    written = plan.write_spec(body=SPEC_BODY, gen=4, owed=[EFFECTS[0]], held_answers=HELD, question={"session_id": "s", "elicitation_id": "e1", "params": {}})
    assert plan.read_spec() == written and (written.gen, written.owed, written.held_answers) == (4, [EFFECTS[0]], HELD)
    assert frontmatter(plan.spec_path)["attention"] == "question"
    assert not set(frontmatter_of(agent_view(plan.spec_path))) & (HIDDEN_FROM_AGENTS | {"attention", "question"})


def test_files_written_before_the_control_fields_still_read_with_defaults(plan):
    for path in (plan.spec_path, plan.plan_path, plan.card_path("CARD-01")):
        assert not set(frontmatter(path)) & set(NEW_FIELDS)  # nothing written while at the default
    spec, card = plan.read_spec(), plan.read_card("CARD-01")
    assert (spec.gen, spec.owed, spec.held_answers, spec.blocked_reason) == (0, [], [], None)
    assert (card.gen, card.owed, card.held_answers) == (0, [], [])


def test_settling_an_owed_effect_is_a_compare_and_set_on_its_marker(plan):
    plan.update_card("CARD-01", with_control)
    plan.update_card("CARD-01", lambda card: setattr(card, "column", "done"))  # frozen: settling still works
    assert plan.settle_effect("CARD-01", "email-7c1d") is True
    assert plan.settle_effect("CARD-01", "email-7c1d") is False  # already settled: a late result changes nothing
    assert plan.settle_effect("CARD-01", "email-0000") is False  # a marker that was never owed
    assert [e.id for e in plan.read_card("CARD-01").owed] == ["commit-2b9e", "interrupt-5a0f", STABLE_ID, "publish-91aa"]
    assert plan.settle_effect("PLAN", "commit-2b9e") is False  # markers are per file


def test_settling_a_document_effect_works_once_frozen(plan, project):
    other = PlanVault.at(project.path, 4, "doc", project.name)
    other.create()
    other.write_spec(body=SPEC_BODY, gen=4, owed=[EFFECTS[0], EFFECTS[1]])
    other.write_spec(status="approved")
    assert other.settle_effect("SPEC", "commit-2b9e") is True
    assert other.read_spec().owed == [EFFECTS[0]]


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda card: setattr(card, "gen", 2), "gen only grows"),
        (lambda card: setattr(card, "gen", -1), "invalid gen"),
        (lambda card: setattr(card, "owed", [EFFECTS[0], replace(EFFECTS[1], id="email-7c1d")]), "duplicate owed effect ids"),
        (lambda card: setattr(card, "owed", [replace(EFFECTS[0], type="sms")]), "invalid owed effect type"),
        (lambda card: setattr(card, "owed", [replace(EFFECTS[0], id="")]), "invalid owed effect"),
        (lambda card: setattr(card, "owed", [replace(EFFECTS[0], gen=True)]), "invalid owed effect"),
        (lambda card: setattr(card, "owed", [replace(EFFECTS[0], gen=5)]), "newer than the file's gen 4"),
        (lambda card: setattr(card, "owed", [replace(EFFECTS[3], id="msg-1")]), "invalid owed message id"),
        (lambda card: setattr(card, "owed", [replace(EFFECTS[3], id=STABLE_ID.upper())]), "invalid owed message id"),
        (lambda card: setattr(card, "gen", True), "invalid gen"),
        (lambda card: setattr(card, "held_answers", [replace(HELD[0], action="maybe")]), "invalid held answer action"),
        (lambda card: setattr(card, "held_answers", [replace(HELD[0], elicitation_id="")]), "invalid held answer"),
    ],
)
def test_invalid_control_fields_are_rejected_without_changes(plan, mutate, message):
    plan.update_card("CARD-01", lambda card: setattr(card, "gen", 4))
    before = plan.card_path("CARD-01").read_bytes()
    with pytest.raises(VaultError, match=message):
        plan.update_card("CARD-01", mutate)
    assert plan.card_path("CARD-01").read_bytes() == before


def test_blocked_is_for_the_plan_document_only_and_needs_its_reason(project):
    plan = PlanVault.at(project.path, 5, "rules", project.name)
    plan.create()
    with pytest.raises(VaultError, match="only PLAN.md can be blocked"):
        plan.write_spec(attention="blocked", blocked_reason="no")
    plan.write_spec(body=SPEC_BODY, status="approved")
    with pytest.raises(VaultError, match="go together"):
        plan.write_plan(body="draft", attention="blocked")
    with pytest.raises(VaultError, match="go together"):
        plan.write_plan(body="draft", blocked_reason="a reason without the attention")
    plan.write_plan(body="draft", gen=2)
    with pytest.raises(VaultError, match="gen only grows"):
        plan.write_plan(gen=1)
    assert plan.read_plan().gen == 2


def test_a_hand_edited_invalid_control_field_makes_the_file_unreadable(plan):
    path = plan.card_path("CARD-01")
    path.write_text(path.read_text().replace("updated_at:", "owed: [{type: fax, id: x, gen: 1}]\nupdated_at:", 1))
    with pytest.raises(VaultError, match="invalid owed effect type"):
        plan.read_card("CARD-01")
