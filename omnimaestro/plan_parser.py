"""Deterministic validation and decomposition of a PLAN.md into card sections."""

import re
from dataclasses import dataclass

CARD_HEADING_RE = re.compile(r"^CARD-(\d{2}): (\S.*)$")
DEPENDS_RE = re.compile(r"^\**Depends on:\**(.*)$")
CARD_ID_RE = re.compile(r"^CARD-\d{2}$")
CARD_REF_RE = re.compile(r"\bCARD-\d{2}\b")
ITEM_RE = re.compile(r"^[-*] \[([ xX])\] (\S.*)$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HEADING_RE = re.compile(r"^(#{1,6}) +(.*)$")
SUBSECTIONS = ("Tasks", "Success Criteria", "References")
EMPTY_DEPENDS = {"", "-", "—", "none", "None"}


class PlanValidationError(Exception):
    """PLAN.md is not decomposable; `errors` holds one readable message per problem."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("PLAN.md is not decomposable:\n" + "\n".join(f"- {e}" for e in errors))


@dataclass(frozen=True)
class CardSection:
    id: str
    title: str
    depends_on: list[str]
    description: str
    tasks: list[str]
    criteria: list[str]
    references: str


@dataclass(frozen=True)
class ParsedPlan:
    patterns: str
    card_dag: str
    cards: list[CardSection]


def fenced(lines: list[str]) -> list[bool]:
    """For each line, whether it is a code fence or inside a fenced block (shared by the PLAN parser and the card files).

    CommonMark rules: a fence opens with 3+ backticks or tildes (up to 3 spaces of indent) and closes only with the
    same character, at least as many, and nothing else on the line.
    """
    mask, fence = [], None
    for line in lines:
        match = FENCE_RE.match(line)
        if fence is None:
            opens = match is not None and not (match.group(1)[0] == "`" and "`" in match.group(2))
            fence = match.group(1) if opens else None
            mask.append(opens)
        else:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) and not match.group(2).strip():
                fence = None
            mask.append(True)
    return mask


def headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """(line index, level, text) of every heading outside fenced code blocks."""
    found = []
    for i, (line, in_fence) in enumerate(zip(lines, fenced(lines))):
        heading = None if in_fence else HEADING_RE.match(line)
        if heading:
            found.append((i, len(heading.group(1)), heading.group(2).strip()))
    return found


def dedent(line: str) -> str:
    if line.startswith("  "):
        return line[2:]
    return line[1:] if line.startswith("\t") else line.lstrip()


def list_items(lines: list[str], item_re: re.Pattern) -> tuple[list[tuple[re.Match, list[str]]], list[str]]:
    """Split lines into items started by `item_re`, each with its dedented continuation lines.

    Blank lines are kept inside an item only when an indented line follows them.
    Returns (items, unexpected non-blank lines).
    """
    items, unexpected, blanks = [], [], 0
    for line in lines:
        if not line.strip():
            blanks += 1
            continue
        match = item_re.match(line)
        if match:
            items.append((match, []))
        elif line[0] in " \t" and items:
            items[-1][1].extend([""] * blanks + [dedent(line)])
        else:
            unexpected.append(line)
        blanks = 0
    return items, unexpected


def _block(lines: list[str]) -> str:
    return "\n".join(lines).strip("\n")


def _item_text(match: re.Match, continuation: list[str]) -> str:
    return "\n".join([match.group(2).rstrip(), *continuation]).rstrip()


def _parse_card(card_id: str, title: str, lines: list[str], errors: list[str]) -> CardSection:
    sub_heads = [(i, text) for i, level, text in headings(lines) if level == 4]
    preamble = lines[: sub_heads[0][0]] if sub_heads else lines

    depends_on: list[str] = []
    depends_lines = [i for i, line in enumerate(preamble) if DEPENDS_RE.match(line.strip())]
    if not depends_lines:
        errors.append(f'{card_id}: missing "Depends on:" line before "#### Tasks" (use "Depends on:" with nothing after it for no dependencies).')
    elif len(depends_lines) > 1:
        errors.append(f'{card_id}: more than one "Depends on:" line.')
    else:
        value = DEPENDS_RE.match(preamble[depends_lines[0]].strip()).group(1).strip()
        if value not in EMPTY_DEPENDS:
            tokens = [t for t in re.split(r"[,\s]+", value) if t]
            bad = [t for t in tokens if not CARD_ID_RE.match(t)]
            if bad:
                errors.append(f'{card_id}: malformed "Depends on:" value "{value}"; expected a comma-separated list of CARD-<kk> or nothing.')
            else:
                depends_on = list(dict.fromkeys(tokens))
    description = _block([line for i, line in enumerate(preamble) if i not in depends_lines])

    sections: dict[str, list[str]] = {}
    for n, (start, name) in enumerate(sub_heads):
        end = sub_heads[n + 1][0] if n + 1 < len(sub_heads) else len(lines)
        if name not in SUBSECTIONS:
            errors.append(f'{card_id}: unexpected heading "#### {name}"; a card section only has "#### Tasks", "#### Success Criteria" and "#### References".')
        elif name in sections:
            errors.append(f'{card_id}: duplicate "#### {name}" section.')
        else:
            sections[name] = lines[start + 1 : end]

    checklists = {}
    for name in ("Tasks", "Success Criteria"):
        if name not in sections:
            errors.append(f'{card_id}: missing "#### {name}" section.')
            checklists[name] = []
            continue
        items, unexpected = list_items(sections[name], ITEM_RE)
        for line in unexpected:
            errors.append(f'{card_id}: unexpected line in "#### {name}": "{line.strip()}"; expected checklist items like "- [ ] ...".')
        if not items and not unexpected:
            errors.append(f'{card_id}: "#### {name}" has no checklist items.')
        checklists[name] = [_item_text(m, cont) for m, cont in items]
    if "References" not in sections:
        errors.append(f'{card_id}: missing "#### References" section.')

    return CardSection(
        id=card_id,
        title=title,
        depends_on=depends_on,
        description=description,
        tasks=checklists["Tasks"],
        criteria=checklists["Success Criteria"],
        references=_block(sections.get("References", [])),
    )


def _cycles(cards: list[CardSection]) -> list[list[str]]:
    graph = {c.id: [d for d in c.depends_on] for c in cards}
    state: dict[str, int] = {}  # 1 = on the DFS stack, 2 = finished
    stack: list[str] = []
    cycles = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for dep in graph[node]:
            if dep not in graph:
                continue
            if state.get(dep) == 1:
                cycles.append(stack[stack.index(dep) :] + [dep])
            elif dep not in state:
                visit(dep)
        stack.pop()
        state[node] = 2

    for node in graph:
        if node not in state:
            visit(node)
    return cycles


def parse_plan(text: str, *, first_card: int | None = None, other_cards: frozenset[str] = frozenset()) -> ParsedPlan:
    """Validate the required PLAN.md structure and decompose it; raises PlanValidationError listing every problem.

    A revision's PLAN (SPEC-3 "Revisions") gives `first_card`, the number its cards start from (then sequential), and
    `other_cards`, the cards of the other revisions, which its `Depends on:` cannot cite.
    """
    lines = text.splitlines()
    heads = headings(lines)
    errors: list[str] = []

    def is_card_heading(level: int, heading: str) -> bool:
        return level == 3 and heading.upper().startswith("CARD")

    def top_section(name: str) -> str | None:
        found = [n for n, (_, level, heading) in enumerate(heads) if level == 2 and heading == name]
        if not found:
            errors.append(f'Missing "## {name}" section.')
            return None
        if len(found) > 1:
            errors.append(f'More than one "## {name}" section.')
        start = heads[found[0]][0]
        end = next((i for i, level, heading in heads[found[0] + 1 :] if level <= 2 or is_card_heading(level, heading)), len(lines))
        content = _block(lines[start + 1 : end])
        if not content.strip():
            errors.append(f'"## {name}" section is empty.')
        return content

    patterns = top_section("Patterns")
    card_dag = top_section("Card DAG")

    cards: list[CardSection] = []
    card_heads = [(n, i, heading) for n, (i, level, heading) in enumerate(heads) if is_card_heading(level, heading)]
    if not card_heads:
        errors.append('No card sections found; expected at least one "### CARD-<kk>: <title>" heading, e.g. "### CARD-01: Setup".')
    for n, start, heading in card_heads:
        match = CARD_HEADING_RE.match(heading)
        if not match:
            errors.append(f'Malformed card heading "### {heading}"; expected "### CARD-<kk>: <title>" with a two-digit number, e.g. "### CARD-01: Setup".')
            continue
        card_id = f"CARD-{match.group(1)}"
        if any(c.id == card_id for c in cards):
            errors.append(f"Duplicate card id {card_id}.")
            continue
        end = next((i for i, level, _ in heads[n + 1 :] if level <= 3), len(lines))
        cards.append(_parse_card(card_id, match.group(2).strip(), lines[start + 1 : end], errors))

    ids = {c.id for c in cards}
    if first_card is not None and cards:
        expected = [f"CARD-{n:02d}" for n in range(first_card, first_card + len(cards))]
        if [c.id for c in cards] != expected:
            errors.append(
                f"The cards of this revision must continue the Plan's numbering: expected {', '.join(expected)} in this order, "
                f"got {', '.join(c.id for c in cards)}."
            )
    for card in cards:
        for dep in card.depends_on:
            if dep in other_cards and dep not in ids:
                errors.append(f'{card.id} depends on {dep}, a card of another revision; "Depends on:" cites only cards of this revision.')
            elif dep not in ids:
                errors.append(f"{card.id} depends on unknown card {dep}.")
    for cycle in _cycles(cards):
        errors.append(f"Dependency cycle: {' -> '.join(cycle)}.")
    for ref in sorted(set(CARD_REF_RE.findall(card_dag or "")) - ids - other_cards):
        errors.append(f'"## Card DAG" references unknown card {ref}.')

    if errors:
        raise PlanValidationError(errors)
    return ParsedPlan(patterns=patterns, card_dag=card_dag, cards=cards)
