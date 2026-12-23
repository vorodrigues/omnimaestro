"""Email through the Gmail API (SPEC-3 "Email pelo Gmail"), against simulated gcloud credentials and a fake Gmail."""

import base64
import json
from email import message_from_bytes, policy
from pathlib import Path

import pytest

from omnimaestro import cli, gmail
from omnimaestro.gmail import LOGIN_COMMAND, GmailChannel
from omnimaestro.notifications import Notifier, SmtpChannel
from conftest import free_port
from fake_google import FakeGoogle
from test_notifications import BASE_URL, blocked_card, smtp_config

ADDR = "me@example.com"
CREDENTIALS = {"type": "authorized_user", "client_id": "client.apps.googleusercontent.com", "client_secret": "client-secret",
               "refresh_token": "refresh-token", "quota_project_id": "my-project"}


@pytest.fixture
def google(monkeypatch):
    google = FakeGoogle()
    monkeypatch.setattr(gmail, "TOKEN_URL", f"{google.url}/token")
    monkeypatch.setattr(gmail, "SEND_URL", f"{google.url}/send")
    yield google
    google.close()


def write_credentials(tmp_path: Path) -> Path:
    """The ADC file `gcloud auth application-default login` leaves in the (temporary) gcloud config dir."""
    path = tmp_path / "gcloud" / "application_default_credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(CREDENTIALS))
    return path


def files(directory: Path) -> dict[str, bytes]:
    return {str(p.relative_to(directory)): p.read_bytes() for p in sorted(directory.rglob("*")) if p.is_file()}


def test_missing_unscoped_or_rejected_credentials_fail_the_startup_with_the_login_command(root, google, tmp_path, monkeypatch):
    def omnigent(url):
        raise AssertionError("the startup went past the credentials validation")

    monkeypatch.setattr(cli, "ensure_omnigent", omnigent)
    argv = ["--root", str(root), "--omnigent-url", f"http://127.0.0.1:{free_port()}", "--email", ADDR]

    def startup_error() -> str:
        with pytest.raises(SystemExit) as exit_info:
            cli.main(argv)
        return str(exit_info.value.code)

    missing = startup_error()
    write_credentials(tmp_path)
    google.scope = "https://www.googleapis.com/auth/cloud-platform"
    unscoped = startup_error()
    google.reject = True
    rejected = startup_error()

    assert "no Application Default Credentials" in missing
    assert "lack the scope https://www.googleapis.com/auth/gmail.send" in unscoped
    assert "were rejected" in rejected and "invalid_grant" in rejected
    for message in (missing, unscoped, rejected):
        assert message.startswith("omnimaestro: error: --email: ")
        assert message.endswith(
            "Log in with: gcloud auth application-default login "
            "--scopes=https://www.googleapis.com/auth/gmail.send,https://www.googleapis.com/auth/cloud-platform")
    assert LOGIN_COMMAND in rejected
    assert google.sent == []


def test_a_blocked_card_email_goes_from_and_to_addr_as_over_smtp_and_nothing_is_written(google, smtp_sink, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    write_credentials(tmp_path)
    before = files(tmp_path)

    gmail_notifier = Notifier(BASE_URL, [GmailChannel(ADDR)])
    gmail_notifier.card_blocked("alpha", 1, blocked_card(), "3 iterations without approval").result(timeout=10)
    gmail_notifier.close()
    smtp_notifier = Notifier(BASE_URL, [SmtpChannel(smtp_config(smtp_sink))])
    smtp_notifier.card_blocked("alpha", 1, blocked_card(), "3 iterations without approval").result(timeout=10)
    smtp_notifier.close()

    [(headers, body)] = google.sent
    assert headers["Authorization"] == "Bearer token-1" and headers["x-goog-user-project"] == "my-project"
    assert len(google.tokens) == 1 and google.tokens[0]["refresh_token"] == "refresh-token"  # the token is kept in memory
    sent = message_from_bytes(base64.urlsafe_b64decode(body["raw"]), policy=policy.default)
    [over_smtp] = smtp_sink.messages
    assert (sent["From"], sent["To"]) == (ADDR, ADDR)
    assert sent["Subject"] == over_smtp["Subject"] == "[Omnimaestro] alpha PLAN-001 CARD-02 blocked: Ingestão bronze"
    assert sent.get_content() == over_smtp.get_content()
    assert "http://localhost:6868/?project=alpha&plan=001&card=CARD-02" in sent.get_content()
    assert files(tmp_path) == before  # no credential or token file written
