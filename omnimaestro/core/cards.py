"""Card rules of the reconciliation engine that need no state: final JSON, verdict divergences, slots, the PR body."""

from __future__ import annotations

import json
import re

from omnimaestro.vault import RESULTS, VERDICTS, Card, Document, LogEntry, PlanVault

GENERATOR, EVALUATOR = "generator", "evaluator"
ACTIVE_COLUMNS = ("executing", "reviewing")
FENCE_RE = re.compile(r"```(?:json)?[ \t]*\n(.*?)```", re.DOTALL)


def parse_final_json(text: str | None) -> dict | None:
    """The JSON object ending an agent turn: the whole text, else the last ```json fenced block, else the outermost {...}."""
    if not text:
        return None
    candidates = [text.strip(), *reversed(FENCE_RE.findall(text))]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def generator_problem(text: str | None) -> str | None:
    """Why `text` is not a valid generator final JSON `{status: "completed", summary}` (None when valid)."""
    final = parse_final_json(text)
    if final is None:
        return "no JSON object was found in the final message"
    if final.get("status") != "completed":
        return '`status` must be "completed"'
    if not isinstance(final.get("summary"), str) or not final["summary"].strip():
        return "`summary` must be a non-empty string"
    return None


def evaluator_problem(text: str | None) -> str | None:
    """Why `text` is not a valid evaluator final JSON `{verdict, criteria: [{id, result, evidence}], summary}`."""
    final = parse_final_json(text)
    if final is None:
        return "no JSON object was found in the final message"
    if final.get("verdict") not in VERDICTS:
        return "`verdict` must be approved or rejected"
    criteria = final.get("criteria")
    if not isinstance(criteria, list) or not all(
        isinstance(c, dict) and isinstance(c.get("id"), str) and c.get("result") in RESULTS and isinstance(c.get("evidence"), str) for c in criteria
    ):
        return "`criteria` must be a list of {id, result: passed | failed, evidence}"
    if not isinstance(final.get("summary"), str):
        return "`summary` must be a string"
    return None


PROBLEMS = {GENERATOR: generator_problem, EVALUATOR: evaluator_problem}


def role(card: Card) -> str:
    return GENERATOR if card.column == "executing" else EVALUATOR


def current_session(card: Card) -> str | None:
    """The session working on the card in its column: the generator in Executing, the current review's evaluator in Reviewing."""
    if card.column == "executing":
        return card.generator_session_id
    return card.current_evaluator if card.column == "reviewing" else None


def verdict_recorded(card: Card) -> bool:
    """The current review is over: its evaluator verdict is the latest entry of the iteration log (an approval waits for its merge)."""
    return card.column == "reviewing" and bool(card.log) and card.log[-1].kind == "evaluator"


def retry_to(card: Card) -> str:
    """Where Retry takes a blocked card: back to Reviewing when its current review ended without a verdict (timeout,
    no final JSON, session start failure, a message never recorded), else to Executing (blocked in Executing, or after
    the evaluator's verdict: rejected at the iteration cap, or a merge that failed)."""
    if card.column != "reviewing":
        return "executing"
    last = next((entry for entry in reversed(card.log) if entry.kind != "blocked"), None)
    return "executing" if last is not None and last.kind == "evaluator" else "reviewing"


def interrupted(card: Card) -> set[str]:
    """The sessions whose interrupt is owed (not confirmed yet)."""
    return {effect.data.get("session_id") for effect in card.owed if effect.type == "interrupt"}


def working(card: Card) -> bool:
    """The card's agent works (it holds an agent slot): active, unblocked, no pending question nor held answer, not
    waiting for a slot after a Retry. Its stage timeout runs only then."""
    return card.column in ACTIVE_COLUMNS and card.attention == "none" and not card.held_answers and not card.awaiting_slot


def slots(card: Card) -> int:
    """Agent slots the card holds: its working session, plus every other session whose interrupt is not confirmed yet."""
    current = current_session(card) if working(card) else None
    return int(working(card)) + len(interrupted(card) - {current, None})


def generator_divergences(card: Card, summary: str) -> list[str]:
    last = card.log[-1] if card.log else None
    submitted = last.text if last is not None and last.kind == "generator" and last.iteration == card.iteration else None
    if submitted is None:
        return ["card_submit was not called"]
    return [f"the card_submit summary differs: {submitted!r}"] if submitted != summary else []


def record_generator(card: Card, summary: str) -> None:
    """The JSON summary replaces the entry card_submit wrote for this iteration."""
    last = card.log[-1] if card.log else None
    entry = LogEntry(card.iteration, "generator", summary)
    if last is not None and last.kind == "generator" and last.iteration == card.iteration:
        card.log[-1] = entry
    else:
        card.log.append(entry)


def record_verdict(card: Card, verdict: dict) -> list[str]:
    """Apply the final JSON verdict to the criteria and the log; returns where the card_set_criterion calls disagree."""
    final = {entry["id"]: entry for entry in verdict["criteria"]}
    divergences = []
    for criterion in card.criteria:
        entry = final.get(criterion.id)
        if entry is None:
            divergences.append(f"{criterion.id} is missing from the final JSON")
            continue
        result, evidence = entry["result"], entry["evidence"].strip()
        if criterion.result != result:
            divergences.append(f"{criterion.id}: card_set_criterion recorded {criterion.result or 'no result'}, the final JSON says {result}")
        elif criterion.evidence != evidence:
            divergences.append(f"{criterion.id}: the card_set_criterion evidence differs")
        criterion.result, criterion.evidence = result, evidence
    ids = {criterion.id for criterion in card.criteria}
    divergences.extend(f"{cid} in the final JSON is not a criterion of the card" for cid in final if cid not in ids)
    card.log.append(LogEntry(card.iteration, "evaluator", verdict["summary"].strip(), verdict["verdict"]))
    return divergences


def pr_body(vault: PlanVault, spec: Document, cards: list[Card]) -> str:
    """Plan title, the first paragraph of the SPEC and the list of cards."""
    summary = next((block.strip() for block in spec.body.split("\n\n") if block.strip() and not block.lstrip().startswith(("#", "---"))), "")
    lines = [f"# {vault.id}: {spec.title or vault.slug}", ""] + ([summary, ""] if summary else [])
    lines += ["## Cards", "", *(f"- {card.id}: {card.title}" for card in cards), ""]
    lines.append("Opened by Omnimaestro: every card was approved by its evaluator and merged into this branch.")
    return "\n".join(lines) + "\n"
