"""Minimal capture SMTP server for tests: accepts every message on a free local port and keeps it in memory."""

from __future__ import annotations

import base64
import socketserver
import threading
from email import message_from_bytes, policy
from email.message import EmailMessage


class SmtpSink:
    def __init__(self) -> None:
        self.messages: list[EmailMessage] = []
        self.envelopes: list[tuple[str, list[str]]] = []  # (MAIL FROM, RCPT TOs) per message
        self.logins: list[tuple[str, str]] = []  # (username, password) from AUTH PLAIN
        sink = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                sink._session(self.rfile, self.wfile)

        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.host, self.port = self._server.server_address
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()  # quick shutdown

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _session(self, rfile, wfile) -> None:
        def reply(*lines: str) -> None:
            wfile.write(b"".join(line.encode() + b"\r\n" for line in lines))
            wfile.flush()

        reply("220 sink ready")
        mail_from, rcpts = "", []
        while line := rfile.readline():
            command = line.decode().rstrip("\r\n")
            verb, _, arg = command.partition(" ")
            verb = verb.upper()
            if verb == "EHLO":
                reply("250-sink", "250 AUTH PLAIN")
            elif verb == "HELO":
                reply("250 sink")
            elif verb == "AUTH":
                _, username, password = base64.b64decode(arg.split(" ", 1)[1]).decode().split("\0")
                self.logins.append((username, password))
                reply("235 authenticated")
            elif verb == "MAIL":
                mail_from, rcpts = arg.split(":", 1)[1].strip().strip("<>"), []
                reply("250 ok")
            elif verb == "RCPT":
                rcpts.append(arg.split(":", 1)[1].strip().strip("<>"))
                reply("250 ok")
            elif verb == "DATA":
                reply("354 end with <CRLF>.<CRLF>")
                data = []
                while (data_line := rfile.readline()) not in (b".\r\n", b""):
                    data_line = data_line[1:] if data_line.startswith(b"..") else data_line
                    data.append(data_line.replace(b"\r\n", b"\n"))  # stored with local line endings, like a mailbox
                self.messages.append(message_from_bytes(b"".join(data), policy=policy.default))
                self.envelopes.append((mail_from, rcpts))
                reply("250 queued")
            elif verb in ("RSET", "NOOP"):
                reply("250 ok")
            elif verb == "QUIT":
                reply("221 bye")
                return
            else:
                reply("502 not implemented")
