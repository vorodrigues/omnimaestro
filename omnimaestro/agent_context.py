"""Deterministic messages to the agent sessions, assembled from the vault files (no LLM).

The first message of each session: every agent gets the Project's guidelines and wikis (read from the main checkout). The generator and
the evaluator also get the SPEC, the Patterns of the PLAN and their card; the evaluator gets the card
definition only, so nothing produced by the generator session reaches it. The follow-up messages to the
generator session (rejection, merge conflict, Retry) carry only what changed, since the session has the rest.
"""

from pathlib import Path

from omnimaestro.gitops import card_branch, plan_branch
from omnimaestro.plan_parser import parse_plan
from omnimaestro.projects import Project
from omnimaestro.vault import MAX_ITERATIONS, VAULT_DIR, Card, Criterion, PlanVault, agent_view
from omnimaestro.vault import _render_card as render_card


def _file(label: str, text: str) -> str:
    return f'<file path="{label}">\n{text.strip()}\n</file>'


def _vault_folder(project: Project, folder: str) -> str:
    """Every text file of `.omnimaestro/<folder>/`, inline; other files by path only."""
    base = project.path / VAULT_DIR / folder
    paths = sorted(p for p in base.rglob("*") if p.is_file() and not any(part.startswith(".") for part in p.relative_to(base).parts)) if base.is_dir() else []
    blocks = []
    for path in paths:
        label = f"{VAULT_DIR}/{folder}/{path.relative_to(base)}"
        try:
            blocks.append(_file(label, path.read_text(encoding="utf-8")))
        except UnicodeDecodeError:
            blocks.append(f"- {label}: not a text file; read it at {path} if needed.")
    return "\n\n".join(blocks) or "(none)"


def _identifiers(rows: list[tuple[str, str]]) -> str:
    return "\n".join(f"- {name}: {value}" for name, value in rows)


def _message(role: str, identifiers: list[tuple[str, str]], project: Project, sections: list[tuple[str, str]], start: str) -> str:
    parts = [
        f"# Omnimaestro {role} assignment",
        "## Identifiers\n\n" + _identifiers(identifiers),
        f"## Guidelines\n\nFrom {project.path / VAULT_DIR / 'guidelines'}:\n\n" + _vault_folder(project, "guidelines"),
        f"## Wikis\n\nFrom {project.path / VAULT_DIR / 'wikis'}:\n\n" + _vault_folder(project, "wikis"),
        *(f"## {title}\n\n{body}" for title, body in sections),
        f"## Start\n\n{start}",
    ]
    return "\n\n".join(parts) + "\n"


def _plan_ids(project: Project, plan: PlanVault, workspace: Path) -> list[tuple[str, str]]:
    return [("Project", project.name), ("Plan", plan.id), ("Workspace (your current directory)", str(workspace))]


def _card_definition(card: Card) -> str:
    """The card as planned: title, description, tasks, criteria and references, without any execution state."""

    def items(entries) -> list[str]:
        return [f"- {entry.id}: " + entry.text.replace("\n", "\n  ") for entry in entries]

    lines = [f"# {card.id}: {card.title}", ""]
    if card.description:
        lines += [card.description, ""]
    lines += ["## Tasks", "", *items(card.tasks), "", "## Success Criteria", "", *items(card.criteria), "", "## References", ""]
    if card.references:
        lines.append(card.references)
    return "\n".join(lines)


def _card_context(project: Project, plan: PlanVault, card: Card, workspace: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    identifiers = _plan_ids(project, plan, workspace) + [
        ("Card", card.id),
        ("Task ids", ", ".join(t.id for t in card.tasks)),
        ("Success criterion ids", ", ".join(c.id for c in card.criteria)),
        ("Card branch (checked out in the workspace)", card_branch(plan.number, card.id)),
        ("Plan branch", plan_branch(plan.number)),
    ]
    sections = [
        ("SPEC", _file("SPEC.md", plan.read_spec().body)),
        ("PLAN Patterns", parse_plan(plan.read_plan().body).patterns),
    ]
    return identifiers, sections


def specifier_message(project: Project, plan: PlanVault, workspace: Path, title: str, description: str) -> str:
    # No vault paths: `.omnimaestro/plans/` holds the engine's control fields, so documents come through agent views.
    identifiers = _plan_ids(project, plan, workspace)
    sections = [("Plan title", title.strip()), ("Initial description", description.strip())]
    start = "Read the inputs, then converse with the user through AskUserQuestion until every agreement is closed, and only then call spec_submit."
    return _message("SPECIFIER", identifiers, project, sections, start)


def planner_message(project: Project, plan: PlanVault, workspace: Path) -> str:
    identifiers = _plan_ids(project, plan, workspace)
    sections = [("Approved SPEC", _file("SPEC.md", agent_view(plan.spec_path)))]
    start = "Write the PLAN for this SPEC and submit it with plan_submit, fixing and resubmitting until it is accepted."
    return _message("PLANNER", identifiers, project, sections, start)


def generator_message(project: Project, plan: PlanVault, card_id: str, workspace: Path, card: Card | None = None) -> str:
    """`card`: the card as it is being written (with its session), instead of the file."""
    path = plan.card_path(card_id)
    view = agent_view(path) if card is None else agent_view(path, render_card(card))
    card = card or plan.read_card(card_id)
    identifiers, sections = _card_context(project, plan, card, workspace)
    sections.append(("Card", _file(path.name, view)))
    start = f"Execute {card.id}: mark each task with card_check_task as you complete it, commit, call card_submit and end with the final JSON."
    return _message("GENERATOR", identifiers, project, sections, start)


def evaluator_message(project: Project, plan: PlanVault, card_id: str, workspace: Path, instructions: str | None = None) -> str:
    """`instructions`: the user's, from a Retry that reopened the review."""
    card = plan.read_card(card_id)
    identifiers, sections = _card_context(project, plan, card, workspace)
    sections.append(("Card", _file(plan.card_path(card_id).name, _card_definition(card))))
    if instructions:
        sections.append(("Instructions from the user", instructions))
    start = f"Evaluate {card.id}: record each criterion with card_set_criterion, then end with the final JSON verdict."
    return _message("EVALUATOR", identifiers, project, sections, start)


def _indent(text: str, prefix: str = "    ") -> str:
    return text.strip().replace("\n", "\n" + prefix)


def _next_iteration(card: Card) -> str:
    return f"iteration {card.iteration + 1} of at most {MAX_ITERATIONS}"


def rejection_message(card: Card, failed: list[Criterion], summary: str) -> str:
    """The failed success criteria of a rejected evaluation, as instructions to the generator session."""
    lines = [
        f"# Omnimaestro: {card.id} rejected ({_next_iteration(card)})",
        "",
        "The evaluator rejected the card. Fix every failed success criterion below, commit, call card_submit again and end the turn with the final JSON.",
        "",
        "## Failed success criteria",
        "",
    ]
    for criterion in failed:
        lines += [f"- {criterion.id}: {_indent(criterion.text, '  ')}", f"  - Evidence: {_indent(criterion.evidence or '(none)')}"]
    if not failed:
        lines.append("(no criterion was marked failed; see the evaluator summary)")
    lines += ["", "## Evaluator summary", "", summary.strip() or "(none)"]
    return "\n".join(lines) + "\n"


def rebase_message(plan: PlanVault, card: Card, conflicts: tuple[str, ...]) -> str:
    """The merge of an approved card conflicted: rebase instructions to the generator session."""
    card_ref, plan_ref = card_branch(plan.number, card.id), plan_branch(plan.number)
    lines = [
        f"# Omnimaestro: {card.id} merge conflict ({_next_iteration(card)})",
        "",
        f"The evaluator approved {card.id}, but merging the card branch `{card_ref}` into the Plan branch `{plan_ref}` conflicts in these files:",
        "",
        *(f"- {path}" for path in conflicts),
        "",
        f"Rebase the card branch onto the Plan branch (`git rebase {plan_ref}`) and resolve the conflicts, keeping the intent of both sides. "
        "Then run the checks of the success criteria again, make sure everything is committed, call card_submit again and end the turn with the final JSON.",
    ]
    return "\n".join(lines) + "\n"


def retry_message(card: Card, instructions: str | None) -> str:
    """A blocked card retried by the user, with the user's optional instructions."""
    lines = [
        f"# Omnimaestro: {card.id} retried",
        "",
        f"{card.id} was blocked and the user retried it. Execute the card again from its current state: complete what is missing, "
        "commit, call card_submit and end the turn with the final JSON.",
    ]
    if instructions and instructions.strip():
        lines += ["", "## Instructions from the user", "", instructions.strip()]
    return "\n".join(lines) + "\n"


# Every message the engine sends starts with ENGINE_HEADER, so the engine's messages are told apart from user chats.
ENGINE_HEADER = "# Omnimaestro"
REPROMPT_HEADER = "# Omnimaestro: final answer missing"
GENERATOR_FINAL = '{"status": "completed", "summary": "<one line per deliverable>"}'
EVALUATOR_FINAL = '{"verdict": "approved" | "rejected", "criteria": [{"id": "C1", "result": "passed" | "failed", "evidence": "<what you checked>"}], "summary": "<one or two sentences>"}'


def reprompt_message(card_id: str, role: str, problem: str) -> str:
    """The generator or evaluator turn ended without a valid final JSON: ask for it again (bounded by the engine)."""
    final = GENERATOR_FINAL if role == "generator" else EVALUATOR_FINAL
    todo = "If the card is not finished, finish it and call card_submit. " if role == "generator" else "Record any criterion still missing with card_set_criterion. "
    lines = [
        REPROMPT_HEADER,
        "",
        f"Your last turn on {card_id} ended without the required final JSON: {problem}.",
        "",
        f"{todo}End the turn with a message that contains only this JSON object, with no code fence and no other text:",
        "",
        final,
    ]
    return "\n".join(lines) + "\n"


def planner_reprompt_message() -> str:
    """The planner's turn ended without a successful plan_submit."""
    return (
        f"{REPROMPT_HEADER}\n\nYour last turn ended without a successful plan_submit. Submit the complete PLAN with plan_submit, "
        "fixing and resubmitting it until it is accepted.\n"
    )


def answer_message(question: str, content: dict | None, action: str) -> str:
    """A user answer to a question that Omnigent no longer holds (the 24 h wait expired): the question and the answer."""
    lines = ["# Omnimaestro: answer to your question", "", "You asked the user:", "", question.strip() or "(no text)", "", "The user answered:", ""]
    if content:
        for asked, given in content.items():
            value = ", ".join(given) if isinstance(given, list) else given
            lines.append(f"- {asked.strip()}: {_indent(str(value), '  ')}")
    else:
        lines.append({"accept": "Allowed.", "decline": "Denied."}.get(action, "Cancelled."))
    lines += ["", "Your question had expired, so the answer comes as this message. Continue from it."]
    return "\n".join(lines) + "\n"
