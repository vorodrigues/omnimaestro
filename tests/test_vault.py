import contextlib
import subprocess
from pathlib import Path

import pytest
import yaml

from omnimaestro import cli
from omnimaestro.vault import (
    Criterion, FrozenFileError, LogEntry, PlanValidationError, PlanVault, Task, VaultError,
    allocate_plan_number, default_branch, init_project_vault, used_plan_numbers,
)
from plan_samples import VALID_PLAN, replace_once

SPEC_BODY = "# SPEC — Exemplo\n\nO QUE fazer, com acentuação e `código`.\n\n---\n\nNão é frontmatter.\n"


def run_git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@localhost", "-c", "core.hooksPath=/dev/null", *args],
        check=True, capture_output=True,
    )


def frontmatter(path: Path) -> dict:
    return yaml.safe_load(path.read_text().split("---\n")[1])


@pytest.fixture
def project(root) -> Path:
    return root / "with-remote"


@pytest.fixture
def plan(project) -> PlanVault:
    vault = PlanVault.at(project, 1, "exemplo", "with-remote")
    vault.create()
    return vault


def approve_spec_and_plan(plan: PlanVault, plan_body: str = VALID_PLAN) -> None:
    plan.write_spec(body=SPEC_BODY, status="approved")
    plan.write_plan(body=plan_body, status="approved")


# --- Structure and --no-vault-versioning ----------------------------------------


def test_init_creates_the_vault_structure_without_touching_gitignore(project):
    vault = init_project_vault(project, versioning=True)
    assert vault == project / ".omnimaestro"
    assert sorted(p.name for p in vault.iterdir()) == ["guidelines", "plans", "wikis"]
    assert not (project / ".gitignore").exists()


def test_no_vault_versioning_gitignores_the_vault_once(project):
    (project / ".gitignore").write_text("node_modules/")  # no trailing newline
    for _ in range(3):
        init_project_vault(project, versioning=False)
    assert (project / ".gitignore").read_text() == "node_modules/\n.omnimaestro/\n"


def test_no_vault_versioning_at_startup_is_idempotent(root, monkeypatch):
    monkeypatch.setattr(cli.uvicorn, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "ensure_omnigent", lambda url: contextlib.nullcontext())
    for _ in range(2):
        cli.main(["--root", str(root), "--no-vault-versioning"])

    gitignore = (root / "with-remote" / ".gitignore").read_text().splitlines()
    assert gitignore.count(".omnimaestro/") == 1
    assert (root / "with-remote" / ".omnimaestro" / "guidelines").is_dir()
    status = subprocess.run(["git", "-C", str(root / "with-remote"), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert status.splitlines() == ["?? .gitignore"]  # the vault itself is ignored


def test_existing_gitignore_entry_variants_are_respected(project):
    (project / ".gitignore").write_text("/.omnimaestro\n")
    init_project_vault(project, versioning=False)
    assert (project / ".gitignore").read_text() == "/.omnimaestro\n"


# --- Frontmatter and body round trip ----------------------------------------------


def test_spec_and_plan_round_trip(plan):
    created = plan.read_spec()
    assert (created.status, created.session_id, created.body) == ("under_development", None, "")
    assert plan.spec_path == plan.path / "SPEC.md" and plan.path.name == "PLAN-001-exemplo"

    spec = plan.write_spec(body=SPEC_BODY, status="under_review", session_id="3c264e73aab84394bc7711ab37832c69")
    assert plan.read_spec() == spec
    assert spec.body == SPEC_BODY and spec.status == "under_review"
    assert frontmatter(plan.spec_path) == {"status": "under_review", "session_id": "3c264e73aab84394bc7711ab37832c69", "updated_at": spec.updated_at}
    assert plan.spec_path.read_text().endswith("---\n" + SPEC_BODY)

    plan.write_spec(status="approved")
    assert plan.read_plan() is None
    doc = plan.write_plan(body=VALID_PLAN, status="under_review", session_id="123")
    assert plan.read_plan() == doc
    assert (doc.body, doc.status, doc.session_id) == (VALID_PLAN, "under_review", "123")
    assert frontmatter(plan.plan_path)["session_id"] == "123"  # quoted, stays a string


def test_title_attention_and_pending_question_are_optional_frontmatter(project):
    """Additive fields: absent while at their default, so older files read unchanged."""
    question = {"session_id": "spec-1", "elicitation_id": "elicit_1", "params": {"message": "Claude has a question", "ask_user_question": {"questions": [{"question": "Qual?", "options": [{"label": "A"}]}]}}}
    plan = PlanVault.at(project, 1, "exemplo", "with-remote")
    plan.create(title="Exemplo de título")
    assert frontmatter(plan.spec_path)["title"] == "Exemplo de título"

    asked = plan.write_spec(body=SPEC_BODY, question=question)
    assert plan.read_spec() == asked and (asked.title, asked.attention, asked.question) == ("Exemplo de título", "question", question)
    assert frontmatter(plan.spec_path)["attention"] == "question"
    plan.write_spec(status="under_review")  # other writes keep the question
    assert plan.read_spec().question == question
    cleared = plan.write_spec(question=None)
    assert (cleared.attention, cleared.question) == ("none", None)
    assert set(frontmatter(plan.spec_path)) == {"status", "session_id", "updated_at", "title"}

    plan.write_spec(status="approved")
    plan.write_plan(session_id="plan-1", question=question)
    assert (plan.read_plan().attention, plan.read_plan().question, plan.read_plan().title) == ("question", question, None)
    plan.write_plan(body=VALID_PLAN, status="approved", question=None)
    plan.create_cards()
    card = plan.update_card("CARD-01", lambda c: [setattr(c, "attention", "question"), setattr(c, "question", question)])
    assert plan.read_card("CARD-01") == card and frontmatter(plan.card_path("CARD-01"))["question"] == question
    assert "question" not in frontmatter(plan.card_path("CARD-02"))


@pytest.mark.edge
def test_a_write_interrupted_before_its_rename_leaves_the_file_as_it_was(plan, monkeypatch):
    plan.write_spec(body="# SPEC\n\nFirst.\n")
    before = plan.spec_path.read_text()

    def crash(src, dst):
        raise OSError("crash before the rename")

    monkeypatch.setattr("omnimaestro.vault.os.replace", crash)
    with pytest.raises(OSError):
        plan.write_spec(body="# SPEC\n\nSecond.\n")
    assert plan.spec_path.read_text() == before and plan.read_spec().body == "# SPEC\n\nFirst.\n"


def test_card_round_trip_preserves_frontmatter_and_body(plan):
    approve_spec_and_plan(plan)
    plan.create_cards()

    def fill(card):
        card.column = "reviewing"
        card.attention = "question"
        card.iteration = 2
        card.branch = "omnimaestro/plan-001-card-02"
        card.generator_session_id = "gen-1"
        card.evaluator_session_ids = ["eval-1", "eval-2"]
        card.tasks[0].done = True
        card.criteria[0] = Criterion("C1", card.criteria[0].text, "passed", "pytest: 3 passed\n\n```\n## not a heading\n```")
        card.criteria[1] = Criterion("C2", card.criteria[1].text, "failed", "")
        card.log += [
            LogEntry(0, "generator", "Did it.\nSecond line."),
            LogEntry(0, "evaluator", "C2 failed.", "rejected"),
            LogEntry(1, "blocked", "Timeout in Executing"),
        ]

    written = plan.update_card("CARD-02", fill)
    assert plan.read_card("CARD-02") == written
    assert written.depends_on == ["CARD-01"]
    assert written.tasks == [Task("T1", "Expor a API", True)]
    assert written.criteria[1].text == "Verificação manual:\n- `GET /` responde;\n- `GET /api` responde."
    assert frontmatter(plan.card_path("CARD-02")) == {
        "id": "CARD-02", "column": "reviewing", "attention": "question", "depends_on": ["CARD-01"], "iteration": 2,
        "branch": "omnimaestro/plan-001-card-02", "generator_session_id": "gen-1",
        "evaluator_session_ids": ["eval-1", "eval-2"], "updated_at": written.updated_at,
    }
    # Writing back what was read changes nothing but updated_at.
    before = plan.card_path("CARD-02").read_text()
    again = plan.update_card("CARD-02", lambda card: None)
    assert before.replace(written.updated_at, again.updated_at) == plan.card_path("CARD-02").read_text()


def test_card_file_shows_task_and_criterion_ids(plan):
    approve_spec_and_plan(plan)
    plan.create_cards()
    plan.check_task("CARD-01", "T2")
    plan.set_criterion("CARD-01", "C1", "passed", "  `uv run pytest`: 13 passed\n")

    body = plan.card_path("CARD-01").read_text().split("---\n", 2)[2]
    assert body == (
        "# CARD-01: Fundação do pacote\n\n"
        "**Objetivo.** Criar a base.\n\n"
        "## Tasks\n\n"
        "- [ ] T1: Criar o pacote\n"
        "- [x] T2: Configurar os testes:\n"
        "  - unidade;\n"
        "  - integração.\n\n"
        "## Success Criteria\n\n"
        "- [x] C1: `uv run pytest` passa\n"
        "  - **Result:** passed\n"
        "  - **Evidence:** `uv run pytest`: 13 passed\n\n"
        "## References\n\n"
        "- [uv](https://docs.astral.sh/uv/)\n\n"
        "## Iteration Log\n"
    )


# --- Mutability ----------------------------------------------------------------------


def test_spec_is_frozen_after_specification(plan):
    plan.write_spec(body=SPEC_BODY, status="approved")
    before = plan.spec_path.read_bytes()
    with pytest.raises(FrozenFileError, match="SPEC.md is approved and frozen"):
        plan.write_spec(body="changed")
    assert plan.spec_path.read_bytes() == before


def test_plan_is_writable_only_in_planning(plan):
    with pytest.raises(FrozenFileError, match="PLAN.md is not writable yet"):
        plan.write_plan(body=VALID_PLAN)
    assert not plan.plan_path.exists()

    approve_spec_and_plan(plan)
    before = plan.plan_path.read_bytes()
    with pytest.raises(FrozenFileError, match="PLAN.md is approved and frozen"):
        plan.write_plan(status="under_review")
    assert plan.plan_path.read_bytes() == before
    assert plan.stage() == "execution"


def test_card_is_frozen_in_done(plan):
    approve_spec_and_plan(plan)
    plan.create_cards()
    plan.update_card("CARD-01", lambda card: setattr(card, "column", "done"))  # the write that freezes it is allowed
    path = plan.card_path("CARD-01")
    before = path.read_bytes()
    for write in (
        lambda: plan.update_card("CARD-01", lambda card: setattr(card, "attention", "blocked")),
        lambda: plan.check_task("CARD-01", "T1"),
        lambda: plan.set_criterion("CARD-01", "C1", "failed", "x"),
        lambda: plan.add_log_entry("CARD-01", LogEntry(0, "generator", "x")),
    ):
        with pytest.raises(FrozenFileError, match="CARD-01: the card is in Done and frozen"):
            write()
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "write, message",
    [
        (lambda p: p.check_task("CARD-01", "T9"), "unknown task T9; tasks are T1, T2"),
        (lambda p: p.set_criterion("CARD-01", "C9", "passed", "x"), "unknown criterion C9; criteria are C1"),
        (lambda p: p.set_criterion("CARD-01", "C1", "ok", "x"), "invalid result 'ok'; expected passed or failed"),
        (lambda p: p.check_task("CARD-09", "T1"), "unknown card CARD-09"),
        (lambda p: p.update_card("CARD-01", lambda c: setattr(c, "column", "doing")), "invalid column 'doing'"),
        (lambda p: p.update_card("CARD-01", lambda c: setattr(c, "iteration", 4)), "invalid iteration 4"),
        (lambda p: p.add_log_entry("CARD-01", LogEntry(0, "evaluator", "x")), "invalid log entry verdict None"),
    ],
)
def test_invalid_card_writes_are_rejected_without_changes(plan, write, message):
    approve_spec_and_plan(plan)
    plan.create_cards()
    before = plan.card_path("CARD-01").read_bytes()
    with pytest.raises(VaultError, match=message):
        write(plan)
    assert plan.card_path("CARD-01").read_bytes() == before


# --- PLAN.md decomposition -------------------------------------------------------------


def test_valid_plan_creates_one_card_file_per_section(plan):
    approve_spec_and_plan(plan)
    cards = plan.create_cards()

    assert sorted(p.name for p in plan.cards_dir.iterdir()) == ["CARD-01-fundacao-do-pacote.md", "CARD-02-api.md", "CARD-03-ui.md"]
    assert [(c.id, c.depends_on) for c in plan.list_cards()] == [("CARD-01", []), ("CARD-02", ["CARD-01"]), ("CARD-03", ["CARD-01", "CARD-02"])]
    assert plan.list_cards() == cards
    for card in cards:
        meta = frontmatter(plan.card_path(card.id))
        assert (meta["column"], meta["attention"], meta["iteration"], meta["evaluator_session_ids"]) == ("backlog", "none", 0, [])
    with pytest.raises(VaultError, match="cards already exist"):
        plan.create_cards()


@pytest.mark.parametrize(
    "old, new, expected",
    [
        ("## Patterns", "## Padrões", 'Missing "## Patterns" section.'),
        ("## Card DAG", "## Dependências", 'Missing "## Card DAG" section.'),
        ("Depends on: CARD-01", "Depends on: CARD-07", "CARD-02 depends on unknown card CARD-07."),
        ("Depends on:\n", "Depends on: CARD-02\n", "Dependency cycle: CARD-01 -> CARD-02 -> CARD-01."),
    ],
    ids=["no-patterns", "no-card-dag", "unknown-dependency", "cycle"],
)
def test_invalid_plan_is_rejected_and_writes_nothing(plan, old, new, expected):
    invalid = replace_once(VALID_PLAN, old, new)
    plan.write_spec(body=SPEC_BODY, status="approved")
    plan.write_plan(session_id="planner-1")  # Planning starts with an empty, under_development PLAN.md
    before = plan.plan_path.read_bytes()

    with pytest.raises(PlanValidationError) as raised:
        plan.write_plan(body=invalid, status="under_review")
    assert expected in raised.value.errors
    assert plan.plan_path.read_bytes() == before
    assert plan.read_plan().status == "under_development"

    # Even an invalid PLAN.md approved behind the vault's back never yields card files.
    plan.plan_path.write_text(plan.plan_path.read_text().replace("under_development", "approved") + invalid)
    with pytest.raises(PlanValidationError) as raised:
        plan.create_cards()
    assert expected in raised.value.errors
    assert not plan.cards_dir.exists()


def test_drafts_under_development_are_not_validated(plan):
    plan.write_spec(status="approved")
    assert plan.write_plan(body="work in progress").body == "work in progress"
    with pytest.raises(VaultError, match="cards are created only from an approved PLAN.md"):
        plan.create_cards()


# --- Numbering ---------------------------------------------------------------------------


def commit_plan_dir(repo: Path, name: str) -> None:
    spec = repo / ".omnimaestro" / "plans" / name / "SPEC.md"
    spec.parent.mkdir(parents=True)
    spec.write_text("---\nstatus: approved\nsession_id: null\nupdated_at: '2026-12-16T00:00:00+00:00'\n---\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-m", name)


def test_plan_numbers_never_collide_with_default_or_plan_branches(project):
    commit_plan_dir(project, "PLAN-001-default")                      # on the default branch
    run_git(project, "checkout", "-b", "omnimaestro/plan-002")
    commit_plan_dir(project, "PLAN-002-first-branch")                 # on a Plan branch
    run_git(project, "checkout", "main")
    run_git(project, "branch", "omnimaestro/plan-004")                # Plan branch whose SPEC is not committed yet
    run_git(project, "checkout", "-b", "feature")
    commit_plan_dir(project, "PLAN-009-unrelated-branch")              # neither default nor Plan branch: ignored
    run_git(project, "checkout", "main")

    assert used_plan_numbers(project) == {1, 2, 4}
    assert allocate_plan_number(project) == 5
    assert allocate_plan_number(project) == 6  # allocated but not yet created: never handed out twice

    PlanVault.at(project, 7, "local-only", "with-remote").create()  # --no-vault-versioning: only in the main checkout
    assert allocate_plan_number(project) == 8


def test_remote_tracking_default_and_plan_branches_count(project, tmp_path):
    commit_plan_dir(project, "PLAN-001-a")
    run_git(project, "push", "origin", "main")
    run_git(project, "checkout", "-b", "omnimaestro/plan-003")
    run_git(project, "push", "origin", "omnimaestro/plan-003")
    run_git(project, "checkout", "main")
    run_git(project, "branch", "-D", "omnimaestro/plan-003")
    run_git(project, "remote", "set-head", "origin", "main")

    assert used_plan_numbers(project) == {1, 3}


def test_first_plan_of_an_empty_repo_is_001(project):
    number = allocate_plan_number(project)
    assert number == 1
    assert PlanVault.at(project, number, "x", "with-remote").path.name == "PLAN-001-x"


def test_card_branches_do_not_count_as_plan_numbers(project):
    commit_plan_dir(project, "PLAN-001-default")
    run_git(project, "branch", "omnimaestro/plan-001")
    run_git(project, "branch", "omnimaestro/plan-001-card-01")
    run_git(project, "branch", "omnimaestro/plan-007-card-01")  # a card branch alone never reserves a Plan number
    assert used_plan_numbers(project) == {1}


def test_default_branch_without_origin_head_prefers_main_over_the_current_branch(project):
    commit_plan_dir(project, "PLAN-001-default")
    run_git(project, "checkout", "-b", "feature")
    assert default_branch(project) == "main"
    run_git(project, "branch", "-m", "main", "trunk")
    run_git(project, "config", "init.defaultBranch", "trunk")
    assert default_branch(project) == "trunk"
    run_git(project, "config", "--unset", "init.defaultBranch")
    assert default_branch(project) == "feature"  # neither init.defaultBranch, main nor master exists
