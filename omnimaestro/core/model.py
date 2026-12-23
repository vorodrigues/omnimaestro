"""Inbox messages and effects of the engine authority.

Every input of the engine is a message in one FIFO inbox, applied one at a time by the authority: user actions
(`Command`), MCP tool calls (`ToolCall`), the periodic `Tick`, SSE `Hint`s, backoff `Wake`-ups and effect results
(`Done`). Applying a message never awaits: it reads and writes the local vault files and emits effects. Executors run
the effects (Omnigent, git, SMTP) off the authority and post their result back as a `Done` carrying the effect, whose
`gen` says which version of its target it was emitted for.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omnimaestro.notifications import Notification
from omnimaestro.omnigent_client import Outgoing
from omnimaestro.vault import HeldAnswer, PlanVault

SPEC, PLAN = "SPEC", "PLAN"
Key = tuple[str, int, str]  # (Project, Plan number, SPEC | PLAN | CARD-kk)
PlanKey = tuple[str, int]


# --- Inbox messages -------------------------------------------------------------


@dataclass(eq=False)
class Command:
    """A user action; `reply` resolves after its validation and intent write (or with the refusal)."""

    name: str
    args: dict
    reply: asyncio.Future


@dataclass(eq=False)
class ToolCall:
    """An MCP tool call of an agent session; `reply` resolves with the MCP CallToolResult."""

    session_id: str | None
    name: str
    arguments: dict
    reply: asyncio.Future


@dataclass(eq=False)
class Tick:
    """Periodic reconciliation: every observed session is read again."""


@dataclass(eq=False)
class Hint:
    """Something happened on a session (SSE): read it again. A hint only; the snapshot is the truth."""

    session_id: str


@dataclass(eq=False)
class Wake:
    """A backoff delay ran out: emit what is due."""


@dataclass(eq=False)
class Done:
    """The result of an effect: `result` on success, else `error`."""

    effect: Effect
    result: Any = None
    error: BaseException | None = None


Message = Command | ToolCall | Tick | Hint | Wake | Done


# --- Effects ----------------------------------------------------------------------


@dataclass(eq=False)
class Effect:
    @property
    def id(self) -> str:
        """In-flight identity: one effect per id runs at a time."""
        raise NotImplementedError


@dataclass(eq=False)
class PreparePlan(Effect):
    """Allocate the Plan number and create its branch and worktree (git); `reply` waits for the SPEC.md write."""

    project: str
    title: str
    description: str
    reply: asyncio.Future = field(repr=False)

    @property
    def id(self) -> str:
        return f"prepare:{id(self.reply)}"


@dataclass(eq=False)
class StartSession(Effect):
    """Create the agent session of a target (it holds an agent slot), labelled with its key; a card's worktree is
    created first. A session of the same agent already labelled with the key and not in `known` (created right before a
    crash or a lost create response, never recorded) is adopted instead; other such orphans are archived."""

    key: Key
    gen: int
    agent: str
    workspace: Path
    title: str
    known: frozenset[str] = frozenset()  # the target's recorded sessions
    since: float | None = None  # epoch seconds of the Plan creation: no older session can be the target's

    @property
    def id(self) -> str:
        return f"start:{'/'.join(map(str, self.key))}"


@dataclass(eq=False)
class PrepareMessage(Effect):
    """Read the newest item of the session an owed message goes to (its `after`), recorded before the first send."""

    key: Key
    effect_id: str
    session_id: str

    @property
    def id(self) -> str:
        return self.effect_id


@dataclass(eq=False)
class SendMessage(Effect):
    """Deliver an owed message (first send, or check-then-resend after an ambiguous failure)."""

    key: Key
    out: Outgoing

    @property
    def id(self) -> str:
        return self.out.stable_id


@dataclass(eq=False)
class SendEmail(Effect):
    key: Key
    effect_id: str
    notification: Notification

    @property
    def id(self) -> str:
        return self.effect_id


@dataclass(eq=False)
class Commit(Effect):
    """The vault commit of a transition (only the Plan's vault, Project hooks skipped)."""

    key: Key
    effect_id: str
    vault: PlanVault
    transition: str
    card: str | None = None

    @property
    def id(self) -> str:
        return self.effect_id


@dataclass(eq=False)
class Observe(Effect):
    """Read a session: gone or not, its pending elicitations and, for `last` (the engine's latest message to it), whether
    the turn answering it is over."""

    key: Key
    gen: int
    session_id: str
    last: Outgoing | None
    texts: bool = False  # a card: once the turn is over, also read the agent texts that answer `last`

    @property
    def id(self) -> str:
        return f"observe:{self.session_id}"


@dataclass
class Observation:
    gone: bool
    elicitations: list[dict] = field(default_factory=list)
    turn: Any = None  # omnigent_client.TurnEnd | None
    texts: list[str] = field(default_factory=list)  # the agent's texts after `last`, oldest first
    chatted: bool = False  # a user message (a chat) follows `last`
    unrecorded: Any = None  # omnigent_client.Unrecorded: Omnigent never recorded `last`


@dataclass(eq=False)
class Interrupt(Effect):
    """Stop the turn of a blocked card's session; the result says whether the snapshot shows it stopped."""

    key: Key
    effect_id: str
    session_id: str

    @property
    def id(self) -> str:
        return self.effect_id


@dataclass(eq=False)
class Merge(Effect):
    """Merge an approved card into the Plan branch and commit the vault (`card_merged`); a conflict is a result."""

    key: Key
    gen: int
    vault: PlanVault

    @property
    def id(self) -> str:
        return f"merge:{'/'.join(map(str, self.key))}"


@dataclass(eq=False)
class Publish(Effect):
    """Push the Plan branch and open its PR, unless the latest revision has its PR record: then only push the commits
    made since. A revision r >= 2 without its record goes to the previous record's PR while GitHub shows it open, else
    to a new PR (SPEC-3-1 "Publicação de uma revision")."""

    key: Key  # the card whose file owes the publish
    effect_id: str
    vault: PlanVault
    title: str
    body: str

    @property
    def id(self) -> str:
        return f"publish:{self.key[0]}/{self.key[1]}"


@dataclass(frozen=True)
class Published:
    """Result of a Publish that owes the record of `revision`: its PR `url`, whether that PR was `opened` now, and the
    state (`merged`, `closed`) GitHub showed for the previous record's PR, if it was not open."""

    revision: int
    url: str
    opened: bool
    previous: str | None = None


@dataclass(eq=False)
class MergePullRequest(Effect):
    """The user's `Merge` of a published Plan: refused while its branch has unpushed commits; once merged, the card
    worktrees and branches are removed. `reply` waits for the recorded result."""

    plan: PlanKey
    url: str
    reply: asyncio.Future = field(repr=False)

    @property
    def id(self) -> str:
        return f"merge-pr:{self.plan[0]}/{self.plan[1]}"


@dataclass(eq=False)
class DeliverAnswer(Effect):
    """Answer the elicitation if Omnigent still holds it (delivered once it leaves the snapshot); `expired` otherwise."""

    key: Key
    answer: HeldAnswer

    @property
    def id(self) -> str:
        return f"answer:{self.answer.elicitation_id}"


@dataclass(eq=False)
class Archive(Effect):
    """Best effort: archive a session nobody works with (created for a rejected Plan or a superseded target)."""

    session_id: str

    @property
    def id(self) -> str:
        return f"archive:{self.session_id}"


@dataclass(eq=False)
class RejectPlan(Effect):
    """Archive every session of the Plan (404 counts as done), then remove its worktrees, branches and folder."""

    plan: PlanKey
    vault: PlanVault
    sessions: list[str]

    @property
    def id(self) -> str:
        return f"reject:{self.plan[0]}/{self.plan[1]}"


@dataclass(eq=False)
class Chat(Effect):
    """A user chat message to the target's current session: not owed, errors go back to the user."""

    session_id: str
    text: str
    reply: asyncio.Future = field(repr=False)
    key: Key | None = None  # the target chatted with

    @property
    def id(self) -> str:
        return f"chat:{id(self.reply)}"
