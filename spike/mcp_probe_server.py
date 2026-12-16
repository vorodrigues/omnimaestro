"""Minimal MCP Streamable HTTP probe server (spike only).

Speaks JSON-RPC 2.0 over POST (JSON responses, no SSE) and logs every request's
path, query, headers and body to a JSONL file, so we can see exactly what an
Omnigent / Claude Code caller sends.

Usage: python mcp_probe_server.py [--port 6899] [--log /tmp/omnimaestro-spike/mcp-log.jsonl]
"""

import argparse
import json
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOOLS = [
    {
        "name": "ping",
        "description": "Spike probe tool. Echoes the note back. Call it when asked to ping Omnimaestro.",
        "inputSchema": {
            "type": "object",
            "properties": {"note": {"type": "string"}},
            "required": ["note"],
        },
    }
]


def make_handler(log_path: str):
    class Handler(BaseHTTPRequestHandler):
        def _log(self, body):
            record = {
                "ts": time.time(),
                "method": self.command,
                "path": self.path,
                "headers": dict(self.headers.items()),
                "body": body,
            }
            with open(log_path, "a") as f:
                f.write(json.dumps(record) + "\n")

        def _send(self, status, payload=None, extra_headers=None):
            data = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            if payload is not None:
                self.send_header("Content-Type", "application/json")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._log(None)
            self._send(405)  # no server-initiated SSE stream

        def do_DELETE(self):
            self._log(None)
            self._send(200)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                msg = json.loads(raw or b"null")
            except ValueError:
                msg = raw.decode(errors="replace")
            self._log(msg)
            if not isinstance(msg, dict) or "id" not in msg:
                self._send(202)  # notifications / responses
                return
            rid, method = msg["id"], msg.get("method")
            if method == "initialize":
                result = {
                    "protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "omnimaestro-probe", "version": "0.0.1"},
                }
                self._send(200, {"jsonrpc": "2.0", "id": rid, "result": result},
                           {"Mcp-Session-Id": uuid.uuid4().hex})
            elif method == "tools/list":
                self._send(200, {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                note = (msg.get("params", {}).get("arguments") or {}).get("note", "")
                text = f"pong: {note} (path={self.path})"
                self._send(200, {"jsonrpc": "2.0", "id": rid,
                                 "result": {"content": [{"type": "text", "text": text}]}})
            elif method == "ping":
                self._send(200, {"jsonrpc": "2.0", "id": rid, "result": {}})
            else:
                self._send(200, {"jsonrpc": "2.0", "id": rid,
                                 "error": {"code": -32601, "message": "Method not found"}})

        def log_message(self, *args):
            pass

    return Handler


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=6899)
    ap.add_argument("--log", default="/tmp/omnimaestro-spike/mcp-log.jsonl")
    a = ap.parse_args()
    ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(a.log)).serve_forever()
