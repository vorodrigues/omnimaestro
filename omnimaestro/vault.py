"""Single reader/writer of each Project's `.omnimaestro/` vault: schemas, mutability rules and Plan numbering."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from omnimaestro.plan_parser import PlanValidationError, dedent, fenced, list_items, parse_plan  # noqa: F401 (re-exported)

if TYPE_CHECKING:
    from omnimaestro.index import Index

VAULT_DIR = ".omnimaestro"
DOC_STATUSES = ("under_development", "under_review", "approved")
COLUMNS = ("backlog", "executing", "reviewing", "done")
ATTENTIONS = ("none", "question", "blocked")
RESULTS = ("passed", "failed")
VERDICTS = ("approved", "rejected")
LOG_KINDS = ("generator", "evaluator", "blocked")
EFFECT_TYPES = ("email", "commit", "interrupt", "message", "publish")
ANSWER_ACTIONS = ("accept", "decline", "cancel")
MAX_ITERATIONS = 3
STAGES = ("specification", "planning", "execution")

PLAN_DIR_RE = re.compile(r"^PLAN-(\d{3,})-(.+)$")
# Plan branches only; card branches (`omnimaestro/plan-<nnn>-card-<kk>`) never count as Plans.
PLAN_BRANCH_RE = re.compile(r"^omnimaestro/plan-(\d+)$")
TASK_RE = re.compile(r"^- \[([ x])\] (T\d+): ?(.*)$")
CRITERION_RE = re.compile(r"^- \[([ x])\] (C\d+): ?(.*)$")
RESULT_RE = re.compile(r"^- \*\*Result:\*\* (passed|failed)$")
EVIDENCE_RE = re.compile(r"^- \*\*Evidence:\*\*(?: (.*))?$")
LOG_RE = re.compile(r"^- \*\*\[(\d+)\] (Generator|Evaluator \((approved|rejected)\)|Blocked):\*\*(?: (.*))?$")
CARD_TITLE_RE = re.compile(r"^# (CARD-\d{2}): (.*)$")
CARD_FILE_RE = re.compile(r"^CARD-(\d{2})-")
# SPEC.md / PLAN.md (revision 1) and SPEC-r<r>.md / PLAN-r<r>.md (revision r >= 2, SPEC-3 "Revisions").
DOCUMENT_RE = re.compile(r"^(SPEC|PLAN)(?:-r(\d+))?\.md$")
STABLE_ID_RE = re.compile(r"^[0-9a-f]{32}$")

KEEP = object()  # "leave unchanged" for optional arguments where None is a meaningful value
log = logging.getLogger(__name__)

# Serializes every read-modify-write so concurrent callers (MCP, UI, engine) never lose updates.
_LOCK = threading.RLock()
_reserved_numbers: dict[Path, set[int]] = {}


class VaultError(Exception):
    """Invalid vault operation: unknown id, invalid value, malformed file, ..."""


class FrozenFileError(VaultError):
    """Write rejected because the target file is immutable in the Plan's current stage."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")  # versions seen by the user differ within a second


def slugify(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")[:48].rstrip("-") or "untitled"


# --- Files --------------------------------------------------------------------


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _dump(frontmatter: dict, body: str) -> str:
    return "---\n" + yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True) + "---\n" + body


def _load(path: Path, text: str | None = None) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8") if text is None else text
    end = text.find("\n---\n", 3)
    if not text.startswith("---\n") or end == -1:
        raise VaultError(f"{path}: missing YAML frontmatter")
    try:
        frontmatter = yaml.safe_load(text[4 : end + 1]) or {}
    except yaml.YAMLError as error:
        raise VaultError(f"{path}: invalid YAML frontmatter: {error}") from None
    if not isinstance(frontmatter, dict):
        raise VaultError(f"{path}: the frontmatter is not a mapping")
    # Hand edits may leave unquoted timestamps that YAML parses as datetimes.
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in frontmatter.items()}, text[end + 5 :]


def _check(path: Path, name: str, value, allowed) -> None:
    if value not in allowed:
        raise VaultError(f"{path}: invalid {name} {value!r}; expected one of {', '.join(map(str, allowed))}")


def _render_item(prefix: str, text: str, indent: str = "  ") -> list[str]:
    first, *rest = text.split("\n")
    return [f"{prefix}{first}".rstrip()] + [f"{indent}{line}" if line else "" for line in rest]


# --- Engine control fields (SPEC.md, PLAN.md and cards; never shown to agents) ---------


@dataclass
class OwedEffect:
    """An external effect a transition made owed, kept in the file until its delivery is confirmed.

    `id` is the effect's unique marker: settling is a compare-and-set on it (`PlanVault.settle_effect`), so a late
    result can never settle a newer effect of the same type. For a `message` it is also the Omnigent `stable_id`
    (32 lowercase hex). `gen` is the file's `gen` of the transition that made the effect owed. `data` is the payload
    of its type, e.g. email `{kind}`, commit `{transition}`, interrupt `{session_id}`, message `{session_id, text}`.
    """

    type: str  # email | commit | interrupt | message | publish
    id: str
    gen: int
    data: dict = field(default_factory=dict)


@dataclass
class HeldAnswer:
    """A user answer recorded at once and delivered to the agent when a slot is free: as the elicitation answer while
    Omnigent still has `elicitation_id`, else as a message with `question` (the question text) and the answer."""

    session_id: str
    elicitation_id: str
    question: str
    content: dict | None = None  # question text -> label/free text (a list when multiSelect); None for tool approvals
    action: str = "accept"  # accept | decline | cancel
    answered_at: str = ""


def _is_gen(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _effects(path: Path, raw, gen: int) -> list[OwedEffect]:
    if not isinstance(raw, list):
        raise VaultError(f"{path}: `owed` must be a list of effects")
    effects = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) - {"type", "id", "gen", "data"}:
            raise VaultError(f"{path}: invalid owed effect {entry!r}")
        effect = OwedEffect(entry.get("type"), entry.get("id"), entry.get("gen"), entry.get("data") or {})
        _check(path, "owed effect type", effect.type, EFFECT_TYPES)
        if not isinstance(effect.id, str) or not effect.id or not _is_gen(effect.gen) or not isinstance(effect.data, dict):
            raise VaultError(f"{path}: invalid owed effect {entry!r}; expected a non-empty id, an integer gen and a data mapping")
        if effect.type == "message" and not STABLE_ID_RE.match(effect.id):
            raise VaultError(f"{path}: invalid owed message id {effect.id!r}; expected the Omnigent stable_id (32 lowercase hex)")
        if effect.gen > gen:
            raise VaultError(f"{path}: owed effect {effect.id} has gen {effect.gen}, newer than the file's gen {gen}")
        effects.append(effect)
    ids = [effect.id for effect in effects]
    if len(set(ids)) != len(ids):
        raise VaultError(f"{path}: duplicate owed effect ids in {ids}")
    return effects


def _held(path: Path, raw) -> list[HeldAnswer]:
    if not isinstance(raw, list):
        raise VaultError(f"{path}: `held_answers` must be a list")
    answers = []
    for entry in raw:
        try:
            answer = HeldAnswer(**entry)
        except TypeError:
            raise VaultError(f"{path}: invalid held answer {entry!r}") from None
        _check(path, "held answer action", answer.action, ANSWER_ACTIONS)
        if not answer.session_id or not answer.elicitation_id or not isinstance(answer.question, str):
            raise VaultError(f"{path}: invalid held answer {entry!r}; expected a session_id, an elicitation_id and the question text")
        answers.append(answer)
    return answers


def _control(path: Path, meta: dict) -> dict:
    """`gen`, `owed` and `held_answers` of a frontmatter (absent = 0 / none, as written before they existed)."""
    gen = meta.get("gen", 0)
    if not _is_gen(gen):
        raise VaultError(f"{path}: invalid gen {gen!r}; expected a non-negative integer")
    return {"gen": gen, "owed": _effects(path, meta.get("owed") or [], gen), "held_answers": _held(path, meta.get("held_answers") or [])}


def _control_meta(item) -> dict:
    """The control fields to write, omitted while at their default."""
    return ({"gen": item.gen} if item.gen != 0 else {}) | (
        {"owed": [asdict(effect) for effect in item.owed]} if item.owed else {}
    ) | ({"held_answers": [asdict(answer) for answer in item.held_answers]} if item.held_answers else {})


def _check_gen(path: Path, before: int, after: int) -> None:
    if after < before:
        raise VaultError(f"{path}: gen only grows ({before} -> {after})")


# --- SPEC.md / PLAN.md --------------------------------------------------------


@dataclass
class Document:
    """SPEC.md or PLAN.md: frontmatter (status, session_id, updated_at) and a verbatim markdown body.

    Additive, optional frontmatter (omitted while at its default): `title` and `description` (the Plan title and
    initial description, SPEC.md only), `attention` (as on cards), `question` and `queued_questions` (the pending
    agent questions, see `Card.question`), and the engine bookkeeping `pending_message` (instructions owed to the
    agent session) and `pending_effect` (the approval commit still owed).
    """

    status: str
    session_id: str | None
    updated_at: str
    body: str
    title: str | None = None
    attention: str = "none"
    question: dict | None = None
    description: str | None = None
    queued_questions: list[dict] = field(default_factory=list)
    pending_message: str | None = None
    pending_effect: str | None = None
    pending_email: str | None = None  # the "submitted for review" email still owed
    briefed_session: str | None = None  # the session that got its first message (recorded once sent)
    reprompts: int = 0  # re-prompts sent since the engine's last other message
    # Control fields of the engine authority (see OwedEffect, HeldAnswer); `blocked_reason` goes with `attention:
    # blocked`, which only PLAN.md can have (a planner that never submitted a valid PLAN).
    gen: int = 0
    owed: list[OwedEffect] = field(default_factory=list)
    held_answers: list[HeldAnswer] = field(default_factory=list)
    blocked_reason: str | None = None
    # The engine's latest message delivered to `session_id` (an Outgoing: session_id, text, stable_id, after, plus its
    # `kind` and resend `attempt`), whose turn end the engine watches; when the Plan was created (SPEC.md; the queue for
    # agent slots is oldest first); and the alerts recorded for the user (SPEC.md: a message Omnigent never recorded).
    last_message: dict | None = None
    created_at: str | None = None
    alerts: list[str] = field(default_factory=list)
    # A revision's SPEC (r >= 2): the PR feedback and the user's instructions it was created with.
    feedback: str | None = None
    instructions: str | None = None


DOCUMENT_OPTIONAL = (
    "queued_questions", "pending_message", "pending_effect", "pending_email", "briefed_session", "reprompts", "blocked_reason", "last_message", "created_at",
    "alerts", "feedback", "instructions",
)
CONTROL = ("gen", "owed", "held_answers")


def _read_document(path: Path) -> Document:
    meta, body = _load(path)
    try:
        document = Document(
            status=meta["status"], session_id=meta["session_id"], updated_at=meta["updated_at"], body=body,
            title=meta.get("title"), attention=meta.get("attention", "none"), question=meta.get("question"),
            description=meta.get("description"), **{name: meta[name] for name in DOCUMENT_OPTIONAL if name in meta},
            **_control(path, meta),
        )
    except KeyError as missing:
        raise VaultError(f"{path}: missing frontmatter field {missing}") from None
    _validate_document(path, document)
    return document


def _validate_document(path: Path, document: Document) -> None:
    _check(path, "status", document.status, DOC_STATUSES)
    _check(path, "attention", document.attention, ATTENTIONS)
    if document.attention == "blocked" and not path.name.startswith("PLAN"):
        raise VaultError(f"{path}: only PLAN.md can be blocked")
    if (document.attention == "blocked") != bool(document.blocked_reason):
        raise VaultError(f"{path}: `attention: blocked` and `blocked_reason` go together")


def _optional_meta(title: str | None, attention: str, question: dict | None, description: str | None = None) -> dict:
    return ({"title": title} if title is not None else {}) | ({"description": description} if description is not None else {}) | (
        {"attention": attention} if attention != "none" else {}
    ) | ({"question": question} if question is not None else {})


def _write_document(path: Path, document: Document) -> None:
    _validate_document(path, document)
    _control(path, _control_meta(document))
    meta = {"status": document.status, "session_id": document.session_id, "updated_at": document.updated_at}
    meta |= _optional_meta(document.title, document.attention, document.question, document.description)
    meta |= {name: getattr(document, name) for name in DOCUMENT_OPTIONAL if getattr(document, name)}
    _atomic_write(path, _dump(meta | _control_meta(document), document.body))


# --- Cards --------------------------------------------------------------------


@dataclass
class Task:
    id: str  # T1..Tn in order of appearance in the PLAN card section
    text: str
    done: bool = False


@dataclass
class Criterion:
    id: str  # C1..Cn in order of appearance in the PLAN card section
    text: str
    result: str | None = None  # passed | failed, once evaluated
    evidence: str | None = None


@dataclass
class LogEntry:
    iteration: int
    kind: str  # generator (summary) | evaluator (summary, with verdict) | blocked (reason)
    text: str
    verdict: str | None = None  # evaluator entries only: approved | rejected


@dataclass
class Card:
    id: str
    title: str
    column: str = "backlog"
    attention: str = "none"
    depends_on: list[str] = field(default_factory=list)
    iteration: int = 0
    branch: str | None = None
    generator_session_id: str | None = None
    evaluator_session_ids: list[str] = field(default_factory=list)
    updated_at: str = ""
    description: str = ""
    tasks: list[Task] = field(default_factory=list)
    criteria: list[Criterion] = field(default_factory=list)
    references: str = ""
    log: list[LogEntry] = field(default_factory=list)
    # Pending agent question (optional frontmatter, set with `attention: question`):
    # {session_id, elicitation_id, params} as received from the Omnigent elicitation.
    question: dict | None = None
    # Engine bookkeeping (optional frontmatter), so a restart never takes stale agent output for current:
    # `review_start` is the length of `evaluator_session_ids` when the card last entered Reviewing;
    # `pending_message` holds the instructions owed to the generator session until they are delivered.
    review_start: int | None = None
    pending_message: str | None = None
    # `pending_effect` names the Done/blocked transition whose email and vault commit are still owed.
    pending_effect: str | None = None
    # Further pending questions of the session, answered after `question` (each in turn).
    queued_questions: list[dict] = field(default_factory=list)
    # A retried card waiting for a free agent slot (not active yet), and the blocked session whose turn is still
    # to be interrupted (still holding its slot).
    awaiting_slot: bool = False
    pending_interrupt: str | None = None
    # The Done/blocked email still owed (tracked apart from the commit: one never gates the other), the sessions
    # that got their first message (recorded once sent), and the re-prompts since the engine's last other message.
    pending_email: str | None = None
    briefed_sessions: list[str] = field(default_factory=list)
    reprompts: int = 0
    # The user's Retry instructions for the assignment of the next evaluator (a Retry back to Reviewing).
    retry_instructions: str | None = None
    # Control fields of the engine authority (see OwedEffect, HeldAnswer).
    gen: int = 0
    owed: list[OwedEffect] = field(default_factory=list)
    held_answers: list[HeldAnswer] = field(default_factory=list)
    # The engine's latest message delivered to the card's current session (an Outgoing: session_id, text, stable_id,
    # after, plus its `kind` and resend `attempt`), whose turn end the engine watches; and the alerts recorded for the user (e.g. an orphaned session).
    last_message: dict | None = None
    alerts: list[str] = field(default_factory=list)
    # The Plan revision whose PLAN created the card (optional frontmatter, omitted at its default: revision 1).
    revision: int = 1

    @property
    def current_evaluator(self) -> str | None:
        """The evaluator of the current review: the last id appended since the card entered Reviewing, if any."""
        ids = self.evaluator_session_ids
        return ids[-1] if len(ids) > (self.review_start or 0) else None


ENGINE_FIELDS = (
    "review_start", "pending_message", "pending_effect", "queued_questions", "awaiting_slot", "pending_interrupt", "pending_email",
    "briefed_sessions", "reprompts", "retry_instructions", "last_message", "alerts",
)  # card bookkeeping the agents never see
CARD_FRONTMATTER = ("id", "column", "attention", "depends_on", "iteration", "branch", "generator_session_id", "evaluator_session_ids", "updated_at")
HIDDEN_FROM_AGENTS = frozenset(ENGINE_FIELDS + DOCUMENT_OPTIONAL + CONTROL)  # engine control fields of every vault file
DOCUMENT_USER_FIELDS = frozenset(("attention", "question"))


def _validate_card(path: Path, card: Card) -> None:
    _control(path, _control_meta(card))
    _check(path, "column", card.column, COLUMNS)
    _check(path, "attention", card.attention, ATTENTIONS)
    if not isinstance(card.revision, int) or isinstance(card.revision, bool) or card.revision < 1:
        raise VaultError(f"{path}: invalid revision {card.revision!r}; expected an integer from 1")
    if not isinstance(card.iteration, int) or not 0 <= card.iteration <= MAX_ITERATIONS:
        raise VaultError(f"{path}: invalid iteration {card.iteration!r}; expected an integer from 0 to {MAX_ITERATIONS}")
    for criterion in card.criteria:
        if criterion.result is not None:
            _check(path, f"result of {criterion.id}", criterion.result, RESULTS)
    for entry in card.log:
        _check(path, "log entry kind", entry.kind, LOG_KINDS)
        if entry.kind == "evaluator":
            _check(path, "log entry verdict", entry.verdict, VERDICTS)


def _render_card(card: Card) -> str:
    lines = [f"# {card.id}: {card.title}", ""]
    if card.description:
        lines += [card.description, ""]
    lines += ["## Tasks", ""]
    for task in card.tasks:
        lines += _render_item(f"- [{'x' if task.done else ' '}] {task.id}: ", task.text)
    lines += ["", "## Success Criteria", ""]
    for criterion in card.criteria:
        lines += _render_item(f"- [{'x' if criterion.result == 'passed' else ' '}] {criterion.id}: ", criterion.text)
        if criterion.result is not None:
            lines.append(f"  - **Result:** {criterion.result}")
            lines += _render_item("  - **Evidence:** ", criterion.evidence or "", indent="    ")
    lines += ["", "## References", ""]
    if card.references:
        lines += [card.references, ""]
    lines += ["## Iteration Log", ""]
    for entry in card.log:
        label = {"generator": "Generator", "evaluator": f"Evaluator ({entry.verdict})", "blocked": "Blocked"}[entry.kind]
        lines += _render_item(f"- **[{entry.iteration}] {label}:** ", entry.text)
    meta = {name: getattr(card, name) for name in CARD_FRONTMATTER} | ({"revision": card.revision} if card.revision != 1 else {}) | _optional_meta(None, "none", card.question)
    meta |= {name: getattr(card, name) for name in ENGINE_FIELDS if getattr(card, name) not in (None, [], False, 0)}
    return _dump(meta | _control_meta(card), "\n".join(lines).rstrip("\n") + "\n")


def agent_view(path: Path, text: str | None = None) -> str:
    """A vault file (card, SPEC.md or PLAN.md; `text` instead of its content) as the agents see it: without the engine
    control fields, nor (SPEC.md, PLAN.md) the document's `attention` and pending question, which are the user's."""
    meta, body = _load(path, text)
    hidden = HIDDEN_FROM_AGENTS | (DOCUMENT_USER_FIELDS if DOCUMENT_RE.match(path.name) else frozenset())
    return _dump({name: value for name, value in meta.items() if name not in hidden}, body)


def _card_sections(path: Path, body: str) -> tuple[re.Match, dict[str, list[str]]]:
    lines = body.split("\n")
    title = CARD_TITLE_RE.match(lines[0])
    # Only column-0 lines matter: every free text written after the PLAN decomposition is indented.
    heads = [(i, line[3:].strip()) for i, (line, in_fence) in enumerate(zip(lines, fenced(lines))) if not in_fence and line.startswith("## ")]
    expected = ["Tasks", "Success Criteria", "References", "Iteration Log"]
    if not title or [text for _, text in heads] != expected:
        raise VaultError(f"{path}: malformed card body; expected '# CARD-<kk>: <title>' and the sections {expected}")
    sections = {"": lines[1 : heads[0][0]]}
    for n, (start, name) in enumerate(heads):
        sections[name] = lines[start + 1 : heads[n + 1][0] if n + 1 < len(heads) else len(lines)]
    return title, sections


def _parse_items(path: Path, lines: list[str], item_re: re.Pattern, section: str) -> list[tuple[re.Match, list[str]]]:
    items, unexpected = list_items(lines, item_re)
    if unexpected:
        raise VaultError(f"{path}: unexpected line in '## {section}': {unexpected[0]!r}")
    return items


def _read_card(path: Path, text: str | None = None) -> Card:
    meta, body = _load(path, text)
    missing = [name for name in CARD_FRONTMATTER if name not in meta]
    if missing:
        raise VaultError(f"{path}: missing frontmatter field(s) {', '.join(missing)}")
    title, sections = _card_sections(path, body)
    if title.group(1) != meta["id"]:
        raise VaultError(f"{path}: title id {title.group(1)} does not match frontmatter id {meta['id']}")

    def text(match: re.Match, continuation: list[str], group: int) -> str:
        return "\n".join([match.group(group) or "", *continuation])

    tasks = [Task(m.group(2), text(m, cont, 3), m.group(1) == "x") for m, cont in _parse_items(path, sections["Tasks"], TASK_RE, "Tasks")]
    criteria = []
    for m, cont in _parse_items(path, sections["Success Criteria"], CRITERION_RE, "Success Criteria"):
        # Result/Evidence are always the last two bullets of an evaluated criterion.
        at = next((i for i in range(len(cont) - 2, -1, -1) if RESULT_RE.match(cont[i]) and EVIDENCE_RE.match(cont[i + 1])), None)
        if at is None:
            criteria.append(Criterion(m.group(2), text(m, cont, 3)))
            continue
        evidence = [EVIDENCE_RE.match(cont[at + 1]).group(1) or ""] + [dedent(line) if line else "" for line in cont[at + 2 :]]
        criteria.append(Criterion(m.group(2), text(m, cont[:at], 3), RESULT_RE.match(cont[at]).group(1), "\n".join(evidence)))
    log = []
    for m, cont in _parse_items(path, sections["Iteration Log"], LOG_RE, "Iteration Log"):
        kind = m.group(2).split(" ")[0].lower()
        log.append(LogEntry(int(m.group(1)), kind, text(m, cont, 4), m.group(3)))

    card = Card(
        **{name: meta[name] for name in CARD_FRONTMATTER},
        title=title.group(2),
        description="\n".join(sections[""]).strip("\n"),
        tasks=tasks,
        criteria=criteria,
        references="\n".join(sections["References"]).strip("\n"),
        log=log,
        question=meta.get("question"),
        review_start=meta.get("review_start"),
        pending_message=meta.get("pending_message"),
        pending_effect=meta.get("pending_effect"),
        queued_questions=meta.get("queued_questions") or [],
        awaiting_slot=bool(meta.get("awaiting_slot", False)),
        pending_interrupt=meta.get("pending_interrupt"),
        pending_email=meta.get("pending_email"),
        briefed_sessions=meta.get("briefed_sessions") or [],
        reprompts=int(meta.get("reprompts") or 0),
        retry_instructions=meta.get("retry_instructions"),
        last_message=meta.get("last_message"),
        alerts=meta.get("alerts") or [],
        revision=meta.get("revision", 1),
        **_control(path, meta),
    )
    _validate_card(path, card)
    return card


def _cards_from_plan(body: str, timestamp: str, revision: int = 1, existing: frozenset[str] = frozenset()) -> list[Card]:
    """The Backlog cards of a PLAN.md of `revision`; PlanValidationError unless it decomposes and every card survives the
    card file round trip (rendered, then read back). A revision r >= 2 continues the numbering of the `existing` cards
    (the other revisions') and depends only on its own cards."""
    first = max((int(card_id[5:]) for card_id in existing), default=0) + 1 if revision > 1 else None
    cards = [
        Card(
            id=section.id,
            revision=revision,
            title=section.title,
            depends_on=section.depends_on,
            updated_at=timestamp,
            description=section.description,
            tasks=[Task(f"T{n}", text) for n, text in enumerate(section.tasks, 1)],
            criteria=[Criterion(f"C{n}", text) for n, text in enumerate(section.criteria, 1)],
            references=section.references,
        )
        for section in parse_plan(body, first_card=first, other_cards=existing).cards
    ]
    errors = []
    for card in cards:
        try:
            back = _read_card(Path(f"{card.id}.md"), _render_card(card))
        except VaultError as error:
            errors.append(f"{card.id} cannot be stored as a card file: {error}")
            continue
        if back != card:
            errors.append(f"{card.id} does not survive the card file round trip; check its code fences and headings")
    if errors:
        raise PlanValidationError(errors)
    return cards


# --- Plans --------------------------------------------------------------------


def plans_dir(base: Path) -> Path:
    """`.omnimaestro/plans/` of a checkout: the Plan worktree (versioned) or the Project's main checkout."""
    return base / VAULT_DIR / "plans"


def plan_dirs(base: Path) -> list[Path]:
    root = plans_dir(base)
    return sorted(p for p in root.iterdir() if p.is_dir() and PLAN_DIR_RE.match(p.name)) if root.is_dir() else []


class PlanVault:
    """Files of one Plan (`PLAN-<nnn>-<slug>/`). Every write enforces the mutability rules and refreshes the index."""

    def __init__(self, path: Path, project: str, index: Index | None = None):
        match = PLAN_DIR_RE.match(path.name)
        if not match:
            raise VaultError(f"{path}: not a Plan directory (expected PLAN-<nnn>-<slug>)")
        self.path = path
        self.project = project
        self.index = index
        self.number = int(match.group(1))
        self.slug = match.group(2)
        self.id = f"PLAN-{self.number:03d}"

    @classmethod
    def at(cls, base: Path, number: int, slug: str, project: str, index: Index | None = None) -> PlanVault:
        return cls(plans_dir(base) / f"PLAN-{number:03d}-{slug}", project, index)

    def revisions(self) -> list[int]:
        """1 (SPEC.md, PLAN.md) and every revision r >= 2 with its SPEC-r<r>.md, in order."""
        found = {int(m.group(2)) for p in self.path.glob("SPEC-r*.md") if (m := DOCUMENT_RE.match(p.name)) and m.group(2) and int(m.group(2)) >= 2}
        return [1, *sorted(found)]

    @property
    def revision(self) -> int:
        """The latest revision: its documents are the Plan's SPEC and PLAN, and its stage is the Plan's."""
        return self.revisions()[-1]

    def document_path(self, kind: str, revision: int | None = None) -> Path:
        """SPEC or PLAN (`kind`) of `revision` (default: the latest)."""
        revision = revision or self.revision
        return self.path / (f"{kind}.md" if revision == 1 else f"{kind}-r{revision}.md")

    @property
    def spec_path(self) -> Path:
        return self.document_path("SPEC")

    @property
    def plan_path(self) -> Path:
        return self.document_path("PLAN")

    @property
    def cards_dir(self) -> Path:
        return self.path / "cards"

    @property
    def pr_path(self) -> Path:
        """Optional `PR.md`: the Plan's pull request, written once it is opened."""
        return self.path / "PR.md"

    def pull_request(self) -> str | None:
        return _load(self.pr_path)[0].get("url") if self.pr_path.is_file() else None

    def record_pull_request(self, url: str) -> None:
        with _LOCK:
            _atomic_write(self.pr_path, _dump({"url": url, "published_at": now()}, f"# {self.id} pull request\n\n{url}\n"))

    def _sync(self) -> None:
        # The files are written: a failing index refresh must not fail (and half-apply) the caller's transition.
        if self.index is not None:
            try:
                self.index.refresh_plan(self.project, self.path)
            except Exception:
                log.exception("Refreshing the index for %s failed; it is refreshed again on the next write or at startup", self.path)

    # Stage, as derived from the files themselves.
    def stage(self) -> str:
        if self.read_spec().status != "approved":
            return "specification"
        plan = self.read_plan()
        return "execution" if plan is not None and plan.status == "approved" else "planning"

    def create(self, session_id: str | None = None, title: str | None = None, description: str | None = None, *, created_at: str | None = None) -> Document:
        """Create the Plan directory with its SPEC.md (`under_development`, empty body, the Plan title and description)."""
        with _LOCK:
            if self.path.exists():
                raise VaultError(f"{self.id}: {self.path} already exists")
            document = Document("under_development", session_id, now(), "", title=title, description=description, created_at=created_at)
            _write_document(self.spec_path, document)
            self._sync()
            return document

    def read_spec(self, revision: int | None = None) -> Document:
        path = self.document_path("SPEC", revision)
        if not path.is_file():
            raise VaultError(f"{self.id}: {path} does not exist")
        return _read_document(path)

    def read_plan(self, revision: int | None = None) -> Document | None:
        path = self.document_path("PLAN", revision)
        return _read_document(path) if path.is_file() else None

    def create_revision(self, feedback: str | None, instructions: str | None) -> int:
        """Start revision r = latest + 1 with its SPEC-r<r>.md (`under_development`, empty body), carrying the Plan title
        and creation time, the feedback and the instructions: the Plan is back in Specification. Allowed only once the
        latest revision's PLAN is approved; every write before then (and the documents of older revisions) stay frozen."""
        with _LOCK:
            if self.stage() != "execution":
                raise FrozenFileError(f"{self.id}: revision {self.revision} is still in {self.stage()}; a new revision starts only after its PLAN is approved")
            first = self.read_spec(1)
            revision = self.revision + 1
            document = Document(
                "under_development", None, now(), "", title=first.title, created_at=first.created_at,
                feedback=(feedback or "").strip() or None, instructions=(instructions or "").strip() or None,
            )
            _write_document(self.document_path("SPEC", revision), document)
            self._sync()
            return revision

    def remove_revision(self, revision: int) -> None:
        """Delete SPEC-r<r>.md and PLAN-r<r>.md of the latest revision r >= 2 while its PLAN is not approved: the Plan is
        back to the previous revision (SPEC-3 "`Reject` de uma revision")."""
        with _LOCK:
            if revision < 2 or revision != self.revision or self.stage() == "execution":
                raise FrozenFileError(f"{self.id}: revision {revision} cannot be rejected (only the latest revision r >= 2, before its PLAN is approved)")
            self.document_path("PLAN", revision).unlink(missing_ok=True)
            self.document_path("SPEC", revision).unlink()
            self._sync()

    def card_ids(self) -> frozenset[str]:
        """Every card id with a file (from the file names: no card is read)."""
        return frozenset(f"CARD-{m.group(1)}" for p in self.cards_dir.glob("CARD-*.md") if (m := CARD_FILE_RE.match(p.name))) if self.cards_dir.is_dir() else frozenset()

    def _decompose(self, body: str) -> list[Card]:
        """The cards of a PLAN body of the latest revision (PlanValidationError unless valid for it)."""
        revision = self.revision
        if revision == 1:
            return _cards_from_plan(body, now())
        own = {card.id for card in self.list_cards(strict=False) if card.revision == revision}
        return _cards_from_plan(body, now(), revision, self.card_ids() - own)

    def write_spec(self, *, body: str | None = None, status: str | None = None, session_id: str | None = None, question=KEEP, **extra) -> Document:
        """Update SPEC.md (None keeps a field; `question` is kept unless given, None clears it). Allowed only while the Plan is in Specification.

        `extra` sets the optional fields (`queued_questions`, `pending_message`, `pending_effect`) as given.
        """
        with _LOCK:
            current = self.read_spec()
            if current.status == "approved":
                raise FrozenFileError(f"{self.id}: SPEC.md is approved and frozen; it can only change while the Plan is in Specification")
            return self._update_document(self.spec_path, current, body, status, session_id, question, **extra)

    def write_plan(self, *, body: str | None = None, status: str | None = None, session_id: str | None = None, question=KEEP, **extra) -> Document:
        """Create/update PLAN.md (None keeps a field; `question` as in `write_spec`). Allowed only while the Plan is in Planning.

        A PLAN.md that becomes `under_review` or `approved` must be decomposable; otherwise
        PlanValidationError is raised and nothing is written.
        """
        with _LOCK:
            stage = self.stage()
            if stage != "planning":
                state = "approved and frozen" if stage == "execution" else "not writable yet (SPEC.md is not approved)"
                raise FrozenFileError(f"{self.id}: PLAN.md is {state}; it can only change while the Plan is in Planning")
            current = self.read_plan() or Document("under_development", None, "", "")
            if (status or current.status) != "under_development":
                self._decompose(body if body is not None else current.body)
            return self._update_document(self.plan_path, current, body, status, session_id, question, **extra)

    def _update_document(self, path: Path, current: Document, body, status, session_id, question, **extra) -> Document:
        unknown = set(extra) - set(DOCUMENT_OPTIONAL + CONTROL + ("attention",))
        if unknown:
            raise VaultError(f"{self.id}: unknown document field(s) {', '.join(sorted(unknown))}")
        document = replace(
            current,
            status=current.status if status is None else status,
            session_id=current.session_id if session_id is None else session_id,
            updated_at=now(),
            body=current.body if body is None else body,
            **extra,
        )
        if question is not KEEP:
            document.question = question
            if document.attention != "blocked":  # a question never unblocks
                document.attention = "none" if question is None else "question"
        _check_gen(path, current.gen, document.gen)
        _write_document(path, document)
        self._sync()
        return document

    def update_document(self, kind: str, mutate: Callable[[Document], None], *, bookkeeping: bool = False) -> Document:
        """Read SPEC.md or PLAN.md (`kind`), apply `mutate` and write it back: the engine authority's single write per transition.

        A transition (default) follows the mutability rules (SPEC only in Specification, PLAN only in Planning; a PLAN
        under review or approved must decompose) and sets `updated_at`. `bookkeeping` changes only the engine control
        fields (hidden from agents), in any stage, and keeps `updated_at` (the version the user reviews).
        A missing PLAN.md starts as `under_development`. `gen` only grows.
        """
        with _LOCK:
            path = self.spec_path if kind == "SPEC" else self.plan_path
            if kind == "SPEC":
                current = self.read_spec()
            else:
                current = self.read_plan() or Document("under_development", None, "", "")
            document = replace(current, queued_questions=list(current.queued_questions), owed=list(current.owed), held_answers=list(current.held_answers))
            mutate(document)
            _check_gen(path, current.gen, document.gen)
            if bookkeeping:
                changed = {name for name in asdict(document) if getattr(document, name) != getattr(current, name)}
                if changed - HIDDEN_FROM_AGENTS:
                    raise VaultError(f"{self.id}: a bookkeeping write of {kind} cannot change {', '.join(sorted(changed - HIDDEN_FROM_AGENTS))}")
            else:
                stage = self.stage()
                if stage != ("specification" if kind == "SPEC" else "planning"):
                    raise FrozenFileError(f"{self.id}: {path.name} is frozen in the {stage} stage")
                if kind == "PLAN" and document.status != "under_development":
                    self._decompose(document.body)
                document.updated_at = now()
            _write_document(path, document)
            self._sync()
            return document

    def settle_document(self, kind: str, effect: str | None = None, *, field: str = "pending_effect", if_value: str | None = None) -> Document:
        """Set SPEC.md's or PLAN.md's `pending_effect` (or `pending_email`): engine bookkeeping, so allowed once frozen
        too. `if_value` writes only while the field still holds that value (e.g. not a newer submission's marker)."""
        with _LOCK:
            path = self.spec_path if kind == "SPEC" else self.plan_path
            document = _read_document(path)
            if getattr(document, field) != effect and if_value in (None, getattr(document, field)):
                _check_gen(path, document.gen, effect if field == "gen" else document.gen)
                setattr(document, field, effect)
                _write_document(path, document)
                self._sync()
            return document

    def card_path(self, card_id: str) -> Path:
        found = sorted(self.cards_dir.glob(f"{card_id}-*.md")) if self.cards_dir.is_dir() else []
        if not found:
            raise VaultError(f"{self.id}: unknown card {card_id}")
        return found[0]

    def read_card(self, card_id: str) -> Card:
        return _read_card(self.card_path(card_id))

    def list_cards(self, *, strict: bool = True) -> list[Card]:
        """Every card; `strict=False` skips (and logs) the files that cannot be read."""
        cards = []
        for path in sorted(self.cards_dir.glob("CARD-*.md")) if self.cards_dir.is_dir() else []:
            try:
                cards.append(_read_card(path))
            except VaultError as error:
                if strict:
                    raise
                log.warning("Skipping an unreadable card file: %s", error)
        return cards

    def cards_created(self) -> bool:
        """The latest revision's approved PLAN already has its card files (all of them, for a revision r >= 2)."""
        if self.revision == 1:
            return self.cards_dir.is_dir() and any(self.cards_dir.iterdir())
        return {section.id for section in parse_plan(self.read_plan().body).cards} <= self.card_ids()

    def create_cards(self) -> list[Card]:
        """Decompose the latest revision's approved PLAN into `cards/CARD-<kk>-<slug>.md` (Backlog). All or nothing."""
        with _LOCK:
            if self.stage() != "execution":
                raise VaultError(f"{self.id}: cards are created only from an approved PLAN.md")
            if self.cards_created():
                raise VaultError(f"{self.id}: cards already exist")
            cards = self._decompose(self.read_plan().body)
            if self.revision > 1:  # next to the earlier revisions' cards, one atomic file each; an interrupted run is completed
                existing = self.card_ids()
                for card in cards:
                    if card.id not in existing:
                        _atomic_write(self.cards_dir / f"{card.id}-{slugify(card.title)}.md", _render_card(card))
                self._sync()
                return cards
            # Written aside (outside the Plan folder, so never committed) and renamed in: all cards or none.
            staging = Path(tempfile.mkdtemp(dir=self.path.parent, prefix=f".{self.path.name}-cards-"))
            for card in cards:
                _atomic_write(staging / f"{card.id}-{slugify(card.title)}.md", _render_card(card))
            if self.cards_dir.is_dir():
                self.cards_dir.rmdir()
            os.replace(staging, self.cards_dir)
            _fsync_dir(self.path)
            self._sync()
            return cards

    def update_card(self, card_id: str, mutate: Callable[[Card], None], *, bookkeeping: bool = False) -> Card:
        """Read the card, apply `mutate` to it and write it back; rejected once the card is in Done.

        `bookkeeping` changes only the engine control fields (hidden from agents), also in Done, and keeps `updated_at`.
        """
        with _LOCK:
            path = self.card_path(card_id)
            current = _read_card(path)
            if current.column == "done" and not bookkeeping:
                raise FrozenFileError(f"{self.id}/{card_id}: the card is in Done and frozen")
            card = _read_card(path)
            mutate(card)
            if (card.id, card.title) != (current.id, current.title):
                raise VaultError(f"{self.id}/{card_id}: the card id and title cannot change")
            _validate_card(path, card)
            _check_gen(path, current.gen, card.gen)
            if bookkeeping:
                changed = {name for name in asdict(card) if getattr(card, name) != getattr(current, name)}
                if changed - HIDDEN_FROM_AGENTS:
                    raise VaultError(f"{self.id}/{card_id}: a bookkeeping write cannot change {', '.join(sorted(changed - HIDDEN_FROM_AGENTS))}")
            else:
                card.updated_at = now()
            _atomic_write(path, _render_card(card))
            self._sync()
            return card

    def settle_card(self, card_id: str, effect: str | None = None, *, field: str = "pending_effect", if_value=KEEP) -> Card:
        """Set a bookkeeping field (`pending_effect` by default; None clears a delivered marker); allowed in Done too.

        `if_value` makes it a compare-and-set: written only while the field still holds that value.
        """
        with _LOCK:
            path = self.card_path(card_id)
            card = _read_card(path)
            if getattr(card, field) != effect and (if_value is KEEP or getattr(card, field) == if_value):
                _check_gen(path, card.gen, effect if field == "gen" else card.gen)
                setattr(card, field, effect)
                _atomic_write(path, _render_card(card))
                self._sync()
            return card

    def settle_effect(self, target: str, effect_id: str) -> bool:
        """Compare-and-set: drop the owed effect `effect_id` from `target` (SPEC, PLAN or CARD-kk) if it is still owed
        there. Engine bookkeeping, so allowed once the file is frozen too. Returns whether it was dropped."""
        with _LOCK:
            if target in ("SPEC", "PLAN"):
                path = self.spec_path if target == "SPEC" else self.plan_path
                item = _read_document(path)
            else:
                path = self.card_path(target)
                item = _read_card(path)
            if effect_id not in [effect.id for effect in item.owed]:
                return False
            item.owed = [effect for effect in item.owed if effect.id != effect_id]
            _write_document(path, item) if target in ("SPEC", "PLAN") else _atomic_write(path, _render_card(item))
            self._sync()
            return True

    def check_task(self, card_id: str, task_id: str) -> Card:
        def mutate(card: Card) -> None:
            task = next((t for t in card.tasks if t.id == task_id), None)
            if task is None:
                raise VaultError(f"{self.id}/{card_id}: unknown task {task_id}; tasks are {', '.join(t.id for t in card.tasks)}")
            task.done = True

        return self.update_card(card_id, mutate)

    def set_criterion(self, card_id: str, criterion_id: str, result: str, evidence: str) -> Card:
        if result not in RESULTS:
            raise VaultError(f"invalid result {result!r}; expected passed or failed")

        def mutate(card: Card) -> None:
            criterion = next((c for c in card.criteria if c.id == criterion_id), None)
            if criterion is None:
                raise VaultError(f"{self.id}/{card_id}: unknown criterion {criterion_id}; criteria are {', '.join(c.id for c in card.criteria)}")
            criterion.result, criterion.evidence = result, evidence.strip()

        return self.update_card(card_id, mutate)

    def add_log_entry(self, card_id: str, entry: LogEntry) -> Card:
        entry = replace(entry, text=entry.text.strip())
        return self.update_card(card_id, lambda card: card.log.append(entry))


# --- Project vault ------------------------------------------------------------


def init_project_vault(project_dir: Path, versioning: bool) -> Path:
    """Create `.omnimaestro/{guidelines,wikis,plans}` in the main checkout (idempotent).

    Without vault versioning, also make sure `.omnimaestro/` is in the Project's `.gitignore`.
    """
    vault = project_dir / VAULT_DIR
    for name in ("guidelines", "wikis", "plans"):
        (vault / name).mkdir(parents=True, exist_ok=True)
    if not versioning:
        gitignore = project_dir / ".gitignore"
        text = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
        if VAULT_DIR not in {line.strip().strip("/") for line in text.splitlines()}:
            gitignore.write_text(text + ("\n" if text and not text.endswith("\n") else "") + f"{VAULT_DIR}/\n", encoding="utf-8")
    return vault


def _git(project_dir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(project_dir), *args], capture_output=True, text=True)


def default_branch(project_dir: Path) -> str:
    """`origin/HEAD` when known; else `init.defaultBranch`, `main` or `master` if it exists (local or on origin); else the current branch."""
    remote_head = _git(project_dir, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if remote_head.returncode == 0:
        return remote_head.stdout.strip().split("/", 1)[1]
    configured = _git(project_dir, "config", "--get", "init.defaultBranch").stdout.strip()
    for name in dict.fromkeys(filter(None, (configured, "main", "master"))):
        if any(_git(project_dir, "rev-parse", "--verify", "--quiet", f"{ref}/{name}").returncode == 0 for ref in ("refs/heads", "refs/remotes/origin")):
            return name
    return _git(project_dir, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()


def used_plan_numbers(project_dir: Path) -> set[int]:
    """Plan numbers present locally, on the default branch (local and remote-tracking) and on every Plan branch."""
    numbers = {int(PLAN_DIR_RE.match(p.name).group(1)) for p in plan_dirs(project_dir)}
    default = default_branch(project_dir)
    refs = _git(project_dir, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes").stdout.split()
    for ref in refs:
        branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref.split("/", 3)[-1]
        plan_branch = PLAN_BRANCH_RE.match(branch)
        if plan_branch:
            numbers.add(int(plan_branch.group(1)))
        elif branch != default:
            continue
        tree = _git(project_dir, "ls-tree", "--name-only", f"{ref}:{VAULT_DIR}/plans")
        numbers |= {int(m.group(1)) for m in map(PLAN_DIR_RE.match, tree.stdout.split()) if m}
    return numbers


def allocate_plan_number(project_dir: Path) -> int:
    """Next Plan number, colliding with no existing Plan nor with numbers already allocated by this process."""
    used = used_plan_numbers(project_dir)  # git reads, outside the vault lock (vault writers never wait for git)
    with _LOCK:
        reserved = _reserved_numbers.setdefault(project_dir.resolve(), set())
        number = max(used | reserved, default=0) + 1
        reserved.add(number)
        return number

