"""Notifications: four deterministic templates sent through pluggable channels (SMTP or Gmail), off the caller's path.

Deep link to a card, opened by the UI as the card modal:
    http://localhost:<port>/?project=<name>&plan=<nnn>&card=<SPEC|PLAN|CARD-kk>
"""

from __future__ import annotations

import logging
import smtplib
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlencode

from omnimaestro.config import Config, SmtpConfig
from omnimaestro.gmail import GmailChannel
from omnimaestro.vault import MAX_ITERATIONS, Card, Document

if TYPE_CHECKING:
    from omnimaestro.events import Event
    from omnimaestro.registry import Registry

log = logging.getLogger(__name__)

SUBJECT_PREFIX = "[Omnimaestro]"
SMTP_TIMEOUT = 30  # seconds
SEND_ATTEMPTS, SEND_RETRY_DELAY = 3, 1.0  # transient SMTP failures: bounded retries, linear backoff (seconds)


@dataclass(frozen=True)
class Notification:
    """Rendered notification: the same event always renders the same notification."""

    subject: str
    body: str  # plain text
    link: str  # deep link to the card


class Channel(Protocol):
    """Pluggable notification channel. `send` may block or raise: the Notifier calls it in a background thread."""

    def send(self, notification: Notification) -> None: ...


class SmtpChannel:
    def __init__(self, config: SmtpConfig):
        self.config = config

    def send(self, notification: Notification) -> None:
        config = self.config
        message = EmailMessage()
        message["Subject"] = notification.subject
        message["From"] = config.from_addr
        message["To"] = config.to_addr
        # Generated at send time, so the rendered content stays deterministic.
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=config.from_addr.rpartition("@")[2] or "localhost")
        message.set_content(notification.body)
        with smtplib.SMTP(config.host, config.port or 0, timeout=SMTP_TIMEOUT) as smtp:
            if config.starttls:
                smtp.starttls()
            if config.username:
                smtp.login(config.username, config.password or "")
            smtp.send_message(message)


def card_url(base_url: str, project: str, plan: int, card: str) -> str:
    """`card` is SPEC, PLAN or CARD-<kk>."""
    return f"{base_url}/?" + urlencode({"project": project, "plan": f"{plan:03d}", "card": card})


# --- Templates ----------------------------------------------------------------


def _item(prefix: str, text: str, indent: str = "  ") -> list[str]:
    first, *rest = text.split("\n")
    return [f"{prefix}{first}".rstrip()] + [f"{indent}{line}".rstrip() for line in rest]


def _target(project: str, plan: int, card: str) -> str:
    return f"{project} PLAN-{plan:03d} {card}"


def _attempt(iteration: int) -> int:
    """The attempt shown to the user, 1 to MAX_ITERATIONS: `iteration` counts the cycles already run (0-based)."""
    return min(iteration + 1, MAX_ITERATIONS)


def _card_lines(card: Card) -> list[str]:
    status = card.column if card.attention == "none" else f"{card.column} ({card.attention})"
    lines = [f"Status: {status}", f"Iteration: {_attempt(card.iteration)} of {MAX_ITERATIONS}", "", "Tasks"]
    for task in card.tasks:
        lines += _item(f"- [{'x' if task.done else ' '}] {task.id}: ", task.text)
    lines += ["", "Success Criteria"]
    for criterion in card.criteria:
        lines += _item(f"- [{'x' if criterion.result == 'passed' else ' '}] {criterion.id}: ", criterion.text)
        lines.append(f"  Result: {criterion.result or 'not evaluated'}")
        lines += _item("  Evidence: ", criterion.evidence or "-", indent="    ")
    return lines


def render_document_submitted(base_url: str, project: str, plan: int, kind: str, document: Document) -> Notification:
    """`kind` is SPEC or PLAN; the body carries the full document."""
    link = card_url(base_url, project, plan, kind)
    target = _target(project, plan, kind)
    lines = [
        f"{target} was submitted and waits for your review: Approve, Regenerate or Reject.",
        f"Open the card in Omnimaestro: {link}",
        "",
        "-" * 72,
        "",
        document.body.rstrip("\n"),
    ]
    return Notification(f"{SUBJECT_PREFIX} {target} submitted for review", "\n".join(lines) + "\n", link)


def render_question(base_url: str, project: str, plan: int, card: str, params: dict) -> Notification:
    """`params` are the elicitation params: `message` and, for AskUserQuestion, `ask_user_question.questions`."""
    link = card_url(base_url, project, plan, card)
    target = _target(project, plan, card)
    lines = [f"The agent of {target} asks for a decision or action from you.", f"Answer in Omnimaestro: {link}"]
    if params.get("message"):
        lines += ["", params["message"]]
    questions = (params.get("ask_user_question") or {}).get("questions") or []
    for n, question in enumerate(questions, 1):
        header = f": {question['header']}" if question.get("header") else ""
        lines += ["", f"Question {n} of {len(questions)}{header}", question["question"]]
        options = question.get("options") or []
        if options:
            lines.append("Choose one or more options:" if question.get("multiSelect") else "Choose one option:")
            for option in options:
                description = option.get("description") or ""
                lines += _item(f"- {option['label']}: " if description else f"- {option['label']}", description)
            lines.append("A free text answer is also accepted.")
        else:
            lines.append("Answer with free text.")
    return Notification(f"{SUBJECT_PREFIX} {target}: the agent has a question", "\n".join(lines) + "\n", link)


def render_card_done(base_url: str, project: str, plan: int, card: Card) -> Notification:
    link = card_url(base_url, project, plan, card.id)
    target = _target(project, plan, card.id)
    lines = [f"{target} ({card.title}) was approved and moved to Done.", f"Open the card in Omnimaestro: {link}", "", *_card_lines(card)]
    return Notification(f"{SUBJECT_PREFIX} {target} done: {card.title}", "\n".join(lines) + "\n", link)


def render_card_blocked(base_url: str, project: str, plan: int, card: Card, reason: str) -> Notification:
    link = card_url(base_url, project, plan, card.id)
    target = _target(project, plan, card.id)
    lines = [
        f"{target} ({card.title}) is blocked: Retry it in Omnimaestro, with optional instructions.",
        f"Open the card in Omnimaestro: {link}",
        "",
        "Block reason",
        reason.strip(),
        "",
        *_card_lines(card),
        "",
        "Iteration Log",
    ]
    for entry in card.log:
        label = {"generator": "Generator", "evaluator": f"Evaluator ({entry.verdict})", "blocked": "Blocked"}[entry.kind]
        lines += _item(f"- [{_attempt(entry.iteration)}] {label}: ", entry.text)
    return Notification(f"{SUBJECT_PREFIX} {target} blocked: {card.title}", "\n".join(lines) + "\n", link)


def render_plan_blocked(base_url: str, project: str, plan: int, reason: str) -> Notification:
    """The planner never submitted a valid PLAN: Regenerate with instructions resumes it."""
    link = card_url(base_url, project, plan, "PLAN")
    target = _target(project, plan, "PLAN")
    lines = [
        f"{target} is blocked: Regenerate it in Omnimaestro with instructions for the planner.",
        f"Open the card in Omnimaestro: {link}",
        "",
        "Block reason",
        reason.strip(),
    ]
    return Notification(f"{SUBJECT_PREFIX} {target} blocked", "\n".join(lines) + "\n", link)


# --- Notifier -----------------------------------------------------------------


class Notifier:
    """Called by the engine for each of the four events. Renders in the caller's thread and sends in the background.

    Without channels (no SMTP nor Gmail configured) nothing is sent: the notifications live only in the UI.
    Each call returns the Future of the send (None without channels); failures are logged, never raised.
    """

    def __init__(self, base_url: str, channels: list[Channel]):
        self.base_url = base_url
        self.channels = channels
        # One worker: notifications go out in the order they happened.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="omnimaestro-notify")

    @classmethod
    def from_config(cls, config: Config) -> Notifier:
        """With `--email`, raises GmailCredentialsError when the credentials are missing, unscoped or rejected."""
        if config.email:
            channels = [GmailChannel(config.email)]
        else:
            channels = [SmtpChannel(config.smtp)] if config.smtp.host else []
        return cls(f"http://localhost:{config.port}", channels)

    def spec_submitted(self, project: str, plan: int, document: Document) -> Future | None:
        return self._dispatch(lambda: render_document_submitted(self.base_url, project, plan, "SPEC", document))

    def plan_submitted(self, project: str, plan: int, document: Document) -> Future | None:
        return self._dispatch(lambda: render_document_submitted(self.base_url, project, plan, "PLAN", document))

    def question(self, project: str, plan: int, card: str, params: dict) -> Future | None:
        """`card` is SPEC, PLAN or CARD-<kk>: the card whose session asked."""
        return self._dispatch(lambda: render_question(self.base_url, project, plan, card, params))

    def card_done(self, project: str, plan: int, card: Card) -> Future | None:
        return self._dispatch(lambda: render_card_done(self.base_url, project, plan, card))

    def card_blocked(self, project: str, plan: int, card: Card, reason: str) -> Future | None:
        return self._dispatch(lambda: render_card_blocked(self.base_url, project, plan, card, reason))

    def on_event(self, registry: Registry, event: Event) -> None:
        """EventBus subscriber: SPEC/PLAN submitted through the MCP tools are notified with the stored document.

        Used without an engine; with one, the engine delivers these emails (owed until actually sent).
        """
        if not self.channels or event.kind not in ("spec_submitted", "plan_submitted"):
            return
        vault = registry.plan_vault(event.project, event.plan)
        if event.kind == "spec_submitted":
            self.spec_submitted(event.project, event.plan, vault.read_spec())
        else:
            self.plan_submitted(event.project, event.plan, vault.read_plan())

    def send_now(self, notification: Notification) -> None:
        """One attempt on every channel, in the caller's thread; raises when a channel failed (the engine keeps the
        email owed and retries it with backoff)."""
        failed = None
        for channel in self.channels:
            try:
                channel.send(notification)
            except Exception as error:
                log.warning("Notification %r failed on %s: %s", notification.subject, type(channel).__name__, error)
                failed = error
        if failed is not None:
            raise failed

    def close(self) -> None:
        """Wait for the pending sends (graceful shutdown)."""
        self._executor.shutdown(wait=True)

    def _dispatch(self, render) -> Future | None:
        if not self.channels:
            return None
        # Rendered now: later changes to the caller's objects do not leak into the notification.
        try:
            notification = render()
        except Exception:  # e.g. a malformed agent question: the caller's transition goes on
            log.exception("Rendering a notification failed; it is not sent")
            return None
        return self._executor.submit(self._send, notification)

    def _send(self, notification: Notification) -> None:
        """Send on every channel; raises (into the returned Future) when a channel failed, so the caller can keep it owed."""
        failed = None
        for channel in self.channels:
            for attempt in range(1, SEND_ATTEMPTS + 1):
                try:
                    channel.send(notification)
                    break
                except (OSError, smtplib.SMTPException) as error:  # transient SMTP/network failures are retried
                    if attempt == SEND_ATTEMPTS:
                        log.exception("Notification %r failed on %s", notification.subject, type(channel).__name__)
                        failed = error
                    else:
                        log.warning("Notification %r failed on %s (attempt %d of %d): %s", notification.subject, type(channel).__name__, attempt, SEND_ATTEMPTS, error)
                        time.sleep(SEND_RETRY_DELAY * attempt)
                except Exception as error:
                    log.exception("Notification %r failed on %s", notification.subject, type(channel).__name__)
                    failed = error
                    break
        if failed is not None:
            raise failed
