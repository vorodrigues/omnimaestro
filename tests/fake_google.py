"""Fake Google OAuth token endpoint and Gmail API for tests, on a free local port: `/token` and `/send`."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from omnimaestro.gmail import GMAIL_SEND


class FakeGoogle:
    def __init__(self) -> None:
        self.scope = f"{GMAIL_SEND} https://www.googleapis.com/auth/cloud-platform"  # granted scopes
        self.reject = False  # the token endpoint answers 400 invalid_grant
        self.tokens: list[dict] = []  # form of each token request
        self.sent: list[tuple[dict, dict]] = []  # (headers, JSON body) of each send
        google = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/token":
                    google.tokens.append({k: v[0] for k, v in parse_qs(body.decode()).items()})
                    status, reply = (400, {"error": "invalid_grant"}) if google.reject else (
                        200, {"access_token": f"token-{len(google.tokens)}", "expires_in": 3599, "scope": google.scope, "token_type": "Bearer"})
                else:
                    google.sent.append((dict(self.headers), json.loads(body)))
                    status, reply = 200, {"id": f"msg-{len(google.sent)}", "labelIds": ["SENT"]}
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
