"""Notifications: the four deterministic emails through a capture SMTP server, and no email channel without SMTP."""

import logging
import smtplib
import socket

import pytest
from fastapi.testclient import TestClient

from omnimaestro.agents import MCP_PATH, SESSION_HEADER
from omnimaestro.app import create_app
from omnimaestro.cli import parse_config
from omnimaestro.config import SmtpConfig
from omnimaestro.events import Event
from omnimaestro.notifications import (
    Notifier,
    SmtpChannel,
    card_url,
    render_card_blocked,
    render_card_done,
    render_document_submitted,
    render_question,
)
from omnimaestro.projects import discover_projects
from omnimaestro.vault import Card, Criterion, Document, LogEntry, PlanVault, Task
from conftest import free_port
from plan_samples import VALID_PLAN

BASE_URL = "http://localhost:6868"
SPEC_BODY = "# SPEC — Ingestão\n\n## Objetivo\n\nCarregar os pedidos na camada bronze.\n\n- Critério: tabela `bronze.pedidos`\n"
QUESTION = {
    "mode": "form",
    "message": "Claude has a question",
    "ask_user_question": {
        "questions": [
            {
                "question": "Qual catálogo usar?",
                "header": "Catalog",
                "multiSelect": False,
                "options": [{"label": "main", "description": "Catálogo padrão"}, {"label": "dev", "description": "Sandbox"}],
            },
            {"question": "Which checks?", "header": "Checks", "multiSelect": True, "options": [{"label": "Row count"}, {"label": "Schema"}]},
        ]
    },
}


def document(body: str = SPEC_BODY) -> Document:
    return Document("under_review", "spec-1", "2026-12-16T10:00:00+00:00", body)


def done_card() -> Card:
    return Card(
        id="CARD-02",
        title="Ingestão bronze",
        column="done",
        iteration=0,
        updated_at="2026-12-16T10:00:00+00:00",
        tasks=[Task("T1", "Criar a tabela bronze", True), Task("T2", "Agendar o job\ncom retry", True)],
        criteria=[
            Criterion("C1", "A tabela existe", "passed", "SELECT count(*) = 42"),
            Criterion("C2", "O job está agendado", "passed", "job run 123\nstatus SUCCESS"),
        ],
        log=[LogEntry(0, "generator", "first try")],
    )


def blocked_card() -> Card:
    card = done_card()
    card.column, card.attention, card.iteration = "reviewing", "blocked", 3
    card.criteria[1] = Criterion("C2", "O job está agendado", "failed", "no job found")
    card.log += [LogEntry(0, "evaluator", "C2 failed", "rejected"), LogEntry(1, "generator", "fixed the schedule"), LogEntry(1, "evaluator", "C2 failed", "rejected"),
                 LogEntry(2, "generator", "retried"), LogEntry(2, "evaluator", "C2 still failed", "rejected"), LogEntry(3, "blocked", "3 iterations without approval")]
    return card


def smtp_config(sink, **overrides) -> SmtpConfig:
    fields = dict(host=sink.host, port=sink.port, username="maestro", password="s3cret", from_addr="omnimaestro@example.com", to_addr="me@example.com", starttls=False)
    return SmtpConfig(**(fields | overrides))


def without_send_headers(message) -> bytes:
    del message["Date"], message["Message-ID"]
    return message.as_bytes()


# Each event: (Notifier call, card in the link, subject, body snippets).
EVENTS = {
    "spec_submitted": (
        lambda n: n.spec_submitted("alpha", 1, document()),
        "SPEC",
        "[Omnimaestro] alpha PLAN-001 SPEC submitted for review",
        ["waits for your review", SPEC_BODY],
    ),
    "plan_submitted": (
        lambda n: n.plan_submitted("alpha", 1, document(VALID_PLAN)),
        "PLAN",
        "[Omnimaestro] alpha PLAN-001 PLAN submitted for review",
        ["waits for your review", VALID_PLAN],
    ),
    "question": (
        lambda n: n.question("alpha", 1, "CARD-02", QUESTION),
        "CARD-02",
        "[Omnimaestro] alpha PLAN-001 CARD-02: the agent has a question",
        [
            "Claude has a question",
            "Question 1 of 2: Catalog\nQual catálogo usar?\nChoose one option:\n- main: Catálogo padrão\n- dev: Sandbox\nA free text answer is also accepted.",
            "Question 2 of 2: Checks\nWhich checks?\nChoose one or more options:\n- Row count\n- Schema\nA free text answer is also accepted.",
        ],
    ),
    "card_done": (
        lambda n: n.card_done("alpha", 1, done_card()),
        "CARD-02",
        "[Omnimaestro] alpha PLAN-001 CARD-02 done: Ingestão bronze",
        [
            "Status: done\nIteration: 1 of 3",
            "Tasks\n- [x] T1: Criar a tabela bronze\n- [x] T2: Agendar o job\n  com retry",
            "Success Criteria\n- [x] C1: A tabela existe\n  Result: passed\n  Evidence: SELECT count(*) = 42\n"
            "- [x] C2: O job está agendado\n  Result: passed\n  Evidence: job run 123\n    status SUCCESS",
        ],
    ),
    "card_blocked": (
        lambda n: n.card_blocked("alpha", 1, blocked_card(), "3 iterations without approval"),
        "CARD-02",
        "[Omnimaestro] alpha PLAN-001 CARD-02 blocked: Ingestão bronze",
        [
            "Block reason\n3 iterations without approval",
            "Status: reviewing (blocked)\nIteration: 3 of 3",
            "- [x] T1: Criar a tabela bronze",
            "- [ ] C2: O job está agendado\n  Result: failed\n  Evidence: no job found",
            "Iteration Log\n- [1] Generator: first try\n- [1] Evaluator (rejected): C2 failed\n- [2] Generator: fixed the schedule\n- [2] Evaluator (rejected): C2 failed\n"
            "- [3] Generator: retried\n- [3] Evaluator (rejected): C2 still failed\n- [3] Blocked: 3 iterations without approval",
        ],
    ),
}


@pytest.mark.parametrize("event", EVENTS)
def test_each_event_sends_exactly_one_email_with_its_content_and_the_card_link(event, smtp_sink):
    send, card, subject, snippets = EVENTS[event]
    notifier = Notifier(BASE_URL, [SmtpChannel(smtp_config(smtp_sink))])

    send(notifier).result(timeout=10)
    notifier.close()

    assert len(smtp_sink.messages) == 1
    message = smtp_sink.messages[0]
    link = f"http://localhost:6868/?project=alpha&plan=001&card={card}"
    assert card_url(BASE_URL, "alpha", 1, card) == link
    assert (message["Subject"], message["From"], message["To"]) == (subject, "omnimaestro@example.com", "me@example.com")
    assert smtp_sink.envelopes == [("omnimaestro@example.com", ["me@example.com"])]
    assert smtp_sink.logins == [("maestro", "s3cret")]
    body = message.get_content()
    assert link in body
    for snippet in snippets:
        assert snippet in body


def test_rendering_the_same_event_twice_gives_identical_emails(smtp_sink):
    renders = [
        lambda: render_document_submitted(BASE_URL, "alpha", 1, "SPEC", document()),
        lambda: render_document_submitted(BASE_URL, "alpha", 1, "PLAN", document(VALID_PLAN)),
        lambda: render_question(BASE_URL, "alpha", 1, "SPEC", QUESTION),
        lambda: render_card_done(BASE_URL, "alpha", 1, done_card()),
        lambda: render_card_blocked(BASE_URL, "alpha", 1, blocked_card(), "timeout"),
    ]
    for render in renders:
        assert render() == render()

    # Sent twice, the emails differ only in the headers generated at send time.
    notifier = Notifier(BASE_URL, [SmtpChannel(smtp_config(smtp_sink))])
    for send, *_ in list(EVENTS.values()) * 2:
        send(notifier).result(timeout=10)
    notifier.close()
    first, second = smtp_sink.messages[:5], smtp_sink.messages[5:]
    assert len(second) == 5
    for a, b in zip(first, second):
        assert a["Date"] and a["Message-ID"] and a["Message-ID"] != b["Message-ID"]
        assert without_send_headers(a) == without_send_headers(b)


def test_without_smtp_events_raise_nothing_and_never_connect(root, monkeypatch, caplog):
    attempts = []
    monkeypatch.setattr(smtplib, "SMTP", lambda *args, **kwargs: attempts.append(("SMTP", args)))
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: attempts.append(("connect", args)))
    project = root / "with-remote"
    plan = PlanVault.at(project, 1, "demo", "with-remote")
    plan.create(session_id="spec-1")
    plan.write_spec(body=SPEC_BODY, status="under_review")
    app = create_app(parse_config(["--root", str(root), "--no-vault-versioning"]), discover_projects(root))
    notifier = app.state.notifier
    assert notifier.channels == []

    for send, *_ in EVENTS.values():
        assert send(notifier) is None
    for kind in ("spec_submitted", "plan_submitted"):
        app.state.events.publish(Event(kind, "with-remote", 1, session="spec-1"))
    notifier.close()

    assert attempts == []
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


def test_spec_and_plan_submitted_through_mcp_are_emailed_with_the_stored_document(root, smtp_sink):
    project = root / "with-remote"
    plan = PlanVault.at(project, 1, "demo", "with-remote")
    plan.create(session_id="spec-1")
    args = ["--root", str(root), "--no-vault-versioning", "--smtp-host", smtp_sink.host, "--smtp-port", str(smtp_sink.port)]
    args += ["--smtp-from", "omnimaestro@example.com", "--smtp-to", "me@example.com"]
    app = create_app(parse_config(args), discover_projects(root))
    client = TestClient(app)

    def call(session: str, name: str, content: str) -> dict:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {"content": content}}}
        return client.post(MCP_PATH, json=request, headers={SESSION_HEADER: session}).json()["result"]

    assert call("spec-1", "spec_submit", SPEC_BODY)["isError"] is False
    plan.write_spec(status="approved")
    plan.write_plan(session_id="plan-1")
    app.state.registry.rebuild_index()
    assert call("plan-1", "plan_submit", VALID_PLAN)["isError"] is False
    app.state.notifier.close()

    assert [m["Subject"] for m in smtp_sink.messages] == [
        "[Omnimaestro] with-remote PLAN-001 SPEC submitted for review",
        "[Omnimaestro] with-remote PLAN-001 PLAN submitted for review",
    ]
    assert SPEC_BODY in smtp_sink.messages[0].get_content()
    assert VALID_PLAN in smtp_sink.messages[1].get_content()
    assert smtp_sink.logins == []  # no username configured: no AUTH
    # The deep link is served by the UI.
    link = card_url("", "with-remote", 1, "SPEC")
    assert link in smtp_sink.messages[0].get_content().replace("http://localhost:6868", "")
    assert client.get(link).status_code == 200


def test_smtp_channel_applies_starttls_and_login(monkeypatch):
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            calls.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            calls.append(("quit",))

        def starttls(self):
            calls.append(("starttls",))

        def login(self, username, password):
            calls.append(("login", username, password))

        def send_message(self, message):
            calls.append(("send", message["To"]))

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    config = SmtpConfig("smtp.example.com", 587, "maestro", "s3cret", "omnimaestro@example.com", "me@example.com", starttls=True)
    SmtpChannel(config).send(render_card_done(BASE_URL, "alpha", 1, done_card()))

    assert calls == [("connect", "smtp.example.com", 587), ("starttls",), ("login", "maestro", "s3cret"), ("send", "me@example.com"), ("quit",)]


def test_a_failing_send_is_logged_never_raises_and_its_future_reports_the_failure(caplog, monkeypatch):
    monkeypatch.setattr("omnimaestro.notifications.SEND_RETRY_DELAY", 0.0)  # the retries, without their real waits
    unreachable = SmtpConfig("127.0.0.1", free_port(), None, None, "omnimaestro@example.com", "me@example.com", starttls=False)
    notifier = Notifier(BASE_URL, [SmtpChannel(unreachable)])

    future = notifier.card_done("alpha", 1, done_card())  # the call itself never raises
    assert isinstance(future.exception(timeout=10), OSError)  # so the engine keeps the email owed
    notifier.close()

    assert any("CARD-02 done" in record.getMessage() and record.exc_info for record in caplog.records)
