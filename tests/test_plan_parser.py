import pytest

from omnimaestro.plan_parser import PlanValidationError, parse_plan
from plan_samples import VALID_PLAN, replace_once


def errors_of(text: str) -> list[str]:
    with pytest.raises(PlanValidationError) as raised:
        parse_plan(text)
    return raised.value.errors


def test_valid_plan_is_decomposed():
    plan = parse_plan(VALID_PLAN)

    assert "# not a heading: inside a code fence" in plan.patterns
    assert plan.patterns.startswith("- Código em EN-US.")
    assert plan.card_dag == "CARD-01 → CARD-02 → CARD-03; CARD-03 também depende de CARD-01."
    assert [(c.id, c.title, c.depends_on) for c in plan.cards] == [
        ("CARD-01", "Fundação do pacote", []),
        ("CARD-02", "API", ["CARD-01"]),
        ("CARD-03", "UI", ["CARD-01", "CARD-02"]),
    ]
    first, second, third = plan.cards
    assert first.description == "**Objetivo.** Criar a base."
    assert first.tasks == ["Criar o pacote", "Configurar os testes:\n- unidade;\n- integração."]
    assert first.criteria == ["`uv run pytest` passa"]
    assert first.references == "- [uv](https://docs.astral.sh/uv/)"
    assert second.criteria == ["A API responde 200", "Verificação manual:\n- `GET /` responde;\n- `GET /api` responde."]
    assert second.references == ""
    assert third.description == ""


@pytest.mark.parametrize(
    "old, new, expected",
    [
        ("## Patterns", "## Padrões", 'Missing "## Patterns" section.'),
        ("## Card DAG\n\nCARD-01 → CARD-02 → CARD-03; CARD-03 também depende de CARD-01.\n", "", 'Missing "## Card DAG" section.'),
        ("CARD-01 → CARD-02 → CARD-03; CARD-03 também depende de CARD-01.\n", "", '"## Card DAG" section is empty.'),
        ("Depends on: CARD-01", "Depends on: CARD-07", "CARD-02 depends on unknown card CARD-07."),
        ("Depends on:\n", "Depends on: CARD-03\n", "Dependency cycle: CARD-01 -> CARD-03 -> CARD-01."),
        ("Depends on:\n", "Depends on: CARD-01\n", "Dependency cycle: CARD-01 -> CARD-01."),
        ("### CARD-02: API", "### CARD-2: API",
         'Malformed card heading "### CARD-2: API"; expected "### CARD-<kk>: <title>" with a two-digit number, e.g. "### CARD-01: Setup".'),
        ("### CARD-02: API", "### CARD-01: API", "Duplicate card id CARD-01."),
        ("Depends on: CARD-01", "", 'CARD-02: missing "Depends on:" line before "#### Tasks" (use "Depends on:" with nothing after it for no dependencies).'),
        ("Depends on: CARD-01", "Depends on: the first card",
         'CARD-02: malformed "Depends on:" value "the first card"; expected a comma-separated list of CARD-<kk> or nothing.'),
        ("#### Tasks\n- [ ] Expor a API\n", "#### Tasks\n", 'CARD-02: "#### Tasks" has no checklist items.'),
        ("#### Tasks\n- [ ] Expor a API\n", "", 'CARD-02: missing "#### Tasks" section.'),
        ("#### Success Criteria\n- [ ] O board aparece\n", "#### Success Criteria\n\n", 'CARD-03: "#### Success Criteria" has no checklist items.'),
        ("- [ ] Expor a API", "- Expor a API",
         'CARD-02: unexpected line in "#### Tasks": "- Expor a API"; expected checklist items like "- [ ] ...".'),
        ("#### References\n- [Vite]", "#### Links\n- [Vite]",
         'CARD-03: unexpected heading "#### Links"; a card section only has "#### Tasks", "#### Success Criteria" and "#### References".'),
        ("#### References\n- [Vite](https://vite.dev/guide/)\n", "", 'CARD-03: missing "#### References" section.'),
        ("também depende de CARD-01.", "também depende de CARD-09.", '"## Card DAG" references unknown card CARD-09.'),
    ],
    ids=[
        "no-patterns", "no-card-dag", "empty-card-dag", "unknown-dependency", "cycle", "self-cycle", "malformed-heading",
        "duplicate-id", "missing-depends-on", "malformed-depends-on", "empty-tasks", "missing-tasks", "empty-criteria",
        "non-checklist-line", "unexpected-subsection", "missing-references", "dag-unknown-card",
    ],
)
def test_invalid_plan_reports_a_specific_error(old, new, expected):
    assert expected in errors_of(replace_once(VALID_PLAN, old, new))


def test_all_errors_are_reported_together_and_readable():
    text = replace_once(replace_once(VALID_PLAN, "## Patterns", "## Padrões"), "Depends on: CARD-01", "Depends on: CARD-07")
    with pytest.raises(PlanValidationError) as raised:
        parse_plan(text)
    assert raised.value.errors == ['Missing "## Patterns" section.', "CARD-02 depends on unknown card CARD-07."]
    assert str(raised.value) == (
        "PLAN.md is not decomposable:\n"
        '- Missing "## Patterns" section.\n'
        "- CARD-02 depends on unknown card CARD-07."
    )


def test_plan_without_cards():
    assert errors_of("## Patterns\n\nx\n\n## Card DAG\n\nnone\n") == [
        'No card sections found; expected at least one "### CARD-<kk>: <title>" heading, e.g. "### CARD-01: Setup".'
    ]
