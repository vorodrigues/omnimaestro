"""Gmail channel (SPEC-3 "Email pelo Gmail"): sends from and to one address through the Gmail API, with the user's
gcloud Application Default Credentials (`gcloud auth application-default login`).

Nothing is written: the credentials file is only read, and the access token lives in memory, refreshed from the
refresh token when it expires.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2

if TYPE_CHECKING:
    from omnimaestro.notifications import Notification

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
LOGIN_COMMAND = f"gcloud auth application-default login --scopes={GMAIL_SEND},https://www.googleapis.com/auth/cloud-platform"
HTTP_TIMEOUT = 30  # seconds
EXPIRY_MARGIN = 60  # seconds: a token this close to its expiry is refreshed first


class GmailCredentialsError(Exception):
    """Missing, unscoped or rejected credentials; the message ends with the login command."""

    def __init__(self, reason: str):
        super().__init__(f"--email: {reason}. Log in with: {LOGIN_COMMAND}")


def credentials_path() -> Path:
    """Where ADC looks for the user's credentials: GOOGLE_APPLICATION_CREDENTIALS, else gcloud's config dir."""
    if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        return Path(os.environ["GOOGLE_APPLICATION_CREDENTIALS"])
    config_dir = os.environ.get("CLOUDSDK_CONFIG") or Path.home() / ".config" / "gcloud"
    return Path(config_dir) / "application_default_credentials.json"


class GmailChannel:
    def __init__(self, address: str):
        """Reads the credentials and gets a first access token; raises GmailCredentialsError (startup validation)."""
        self.address = address
        path = credentials_path()
        try:
            credentials = json.loads(path.read_text())
        except (OSError, ValueError):
            raise GmailCredentialsError(f"no Application Default Credentials at {path}") from None
        if credentials.get("type") != "authorized_user":
            raise GmailCredentialsError(f"the Application Default Credentials at {path} are not a user login")
        self._credentials = credentials
        self._token, self._expiry = "", 0.0
        self._lock = threading.Lock()
        self._access_token()

    def _access_token(self) -> str:
        with self._lock:
            if time.monotonic() < self._expiry - EXPIRY_MARGIN:
                return self._token
            credentials = self._credentials
            response = httpx2.post(TOKEN_URL, timeout=HTTP_TIMEOUT, data={
                "grant_type": "refresh_token",
                "client_id": credentials.get("client_id", ""),
                "client_secret": credentials.get("client_secret", ""),
                "refresh_token": credentials.get("refresh_token", ""),
            })
            if response.status_code != 200:
                raise GmailCredentialsError(f"the Application Default Credentials were rejected ({response.text.strip()})")
            token = response.json()
            if GMAIL_SEND not in token.get("scope", "").split():
                raise GmailCredentialsError(f"the Application Default Credentials lack the scope {GMAIL_SEND}")
            self._token, self._expiry = token["access_token"], time.monotonic() + float(token.get("expires_in", 0))
            return self._token

    def send(self, notification: Notification) -> None:
        message = EmailMessage()
        message["Subject"] = notification.subject
        message["From"] = message["To"] = self.address
        # Generated at send time, so the rendered content stays deterministic.
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=self.address.rpartition("@")[2] or "localhost")
        message.set_content(notification.body)
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        if self._credentials.get("quota_project_id"):
            headers["x-goog-user-project"] = self._credentials["quota_project_id"]
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        httpx2.post(SEND_URL, json={"raw": raw}, headers=headers, timeout=HTTP_TIMEOUT).raise_for_status()
