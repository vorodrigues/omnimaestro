"""Stand-in for an Omnigent server (0.20.0 API shapes), run in-process (`FakeOmnigent`) or as a script (`python fake_omnigent.py PORT`).

It records every request, keeps agents/projects/sessions in memory, and lets tests script responses:
`fake.script(method, path, status, body)` overrides a route; `fake.streams[session_id]` is the raw SSE body of its stream
(sent on every connection, then `[DONE]`). A message sent to a session becomes a user item and makes it `running`;
`fake.reply(session_id, text)` plays the agent: it ends the turn with an assistant message, makes the session `idle`
and queues the turn-end SSE event for the next stream connection only (`fake.once[session_id]`).
"""

import hashlib
import io
import json
import sys
import tarfile
import threading
import uuid
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import yaml

HOST_ID = "79b01d85412c4fb184c685f96a7122f3"


@dataclass
class Recorded:
    method: str
    path: str
    query: dict
    headers: dict
    body: bytes

    @property
    def json(self):
        return json.loads(self.body) if self.body else None


def sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def not_found() -> tuple[int, dict]:
    return 404, {"error": {"code": "not_found", "message": "Not found."}}


def bundle_part(content_type: str, body: bytes) -> bytes | None:
    message = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body)
    for part in message.iter_parts():
        if part.get_param("name", header="content-disposition") == "bundle":
            return part.get_payload(decode=True)
    return None


class FakeOmnigent:
    def __init__(self):
        self.requests: list[Recorded] = []
        self.overrides: dict[tuple[str, str], tuple[int, object]] = {}
        self.streams: dict[str, str] = {}
        self.once: dict[str, list[str]] = {}
        self.once_lock = threading.Lock()  # reply() (test thread) and stream connections (server threads)
        self.hosts = [{"host_id": HOST_ID, "name": "fake", "owner": "local", "status": "online", "configured_harnesses": {"native-claude": True}}]
        self.agents: dict[str, dict] = {}
        self.agent_digests: dict[str, str] = {}
        self.projects: list[dict] = []
        self.sessions: dict[str, dict] = {}
        self.server: ThreadingHTTPServer | None = None

    # --- Test helpers -----------------------------------------------------

    def script(self, method: str, path: str, status: int, body) -> None:
        self.overrides[(method, path)] = (status, body)

    def reply(self, session_id: str, text: str) -> None:
        item = {"id": "item_" + uuid.uuid4().hex, "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
        session = self.sessions[session_id]
        session["items"] = [*session.get("items", []), item]
        session["status"] = "idle"
        with self.once_lock:
            self.once.setdefault(session_id, []).append(sse("session.status", {"status": "idle", "response_id": "resp_claude_" + uuid.uuid4().hex}))

    def calls(self, method: str | None = None, path: str | None = None) -> list[Recorded]:
        return [r for r in self.requests if (method is None or r.method == method) and (path is None or r.path == path)]

    def start(self, port: int = 0) -> str:
        self.server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(self))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # --- Routes -----------------------------------------------------------

    def handle(self, request: Recorded) -> tuple[int, object]:
        method, parts = request.method, request.path.strip("/").split("/")
        if (method, request.path) in self.overrides:
            return self.overrides[(method, request.path)]
        if request.path in ("/health", "/v1/info"):
            return 200, {"status": "ok"}
        if request.path == "/v1/hosts":
            return 200, {"hosts": self.hosts}
        if request.path == "/v1/agents":
            return self.install_agent(request) if method == "POST" else (200, {"object": "list", "data": list(self.agents.values()), "has_more": False})
        if parts[:2] == ["v1", "agents"] and len(parts) == 3:
            return (200, self.agents[parts[2]]) if parts[2] in self.agents else not_found()
        if request.path == "/v1/projects":
            if method == "GET":
                return 200, {"object": "list", "data": self.projects}
            name = request.json["name"]
            if any(p["name"] == name for p in self.projects):
                return 409, {"error": {"code": "already_exists", "message": f"Project {name!r} already exists"}}
            project = {"id": uuid.uuid4().hex, "object": "project", "name": name, "config": {}}
            self.projects.append(project)
            return 200, project
        if request.path == "/v1/sessions" and method == "POST":
            session_id = uuid.uuid4().hex
            self.sessions[session_id] = {
                "id": session_id, "status": "idle", "runner_online": True, "harness": "claude-native", "archived": False,
                "items": [], "pending_elicitations": [], "pending_inputs": [], **request.json,
            }
            return 201, self.sessions[session_id]
        if parts[:2] == ["v1", "sessions"] and len(parts) >= 3:
            session = self.sessions.get(parts[2])
            if session is None:
                return not_found()
            rest = parts[3:]
            if not rest and method == "GET":
                return 200, {**session, "items": session.get("items", [])[-100:]}  # like Omnigent: the latest 100 items
            if not rest and method == "PATCH":
                session.update(request.json)
                return 200, session
            if rest == ["items"]:
                items = session.get("items", [])
                items = items if request.query.get("order", ["asc"])[0] == "asc" else items[::-1]
                limit = int(request.query.get("limit", ["100"])[0])
                return 200, {"object": "list", "data": items[:limit], "has_more": len(items) > limit}
            if rest == ["events"] and request.json.get("type") == "interrupt":
                session["status"] = "idle"
                return 200, {"queued": False}
            if rest == ["events"]:
                message = {"id": "item_" + uuid.uuid4().hex, "type": "message", "role": "user", "content": request.json["data"]["content"]}
                session["items"] = [*session.get("items", []), message]
                session["status"] = "running"
                return 200, {"queued": True, "pending_id": uuid.uuid4().hex}
            if rest[:1] == ["elicitations"] and rest[2:] == ["resolve"]:
                pending = session["pending_elicitations"]
                if not any(e["elicitation_id"] == rest[1] for e in pending):
                    return not_found()
                session["pending_elicitations"] = [e for e in pending if e["elicitation_id"] != rest[1]]
                return 202, {"queued": False}
            if rest == ["resources", "terminals"]:
                return 200, {"object": "list", "data": [{"id": "terminal_claude_main", "object": "session.resource", "type": "terminal"}]}
        if parts[:2] == ["v1", "hosts"] and parts[3:] == ["runners"]:
            return 200, {"runner_id": "runner_" + uuid.uuid4().hex, "status": "launching"}
        if parts[:2] == ["v1", "runners"] and parts[3:] == ["status"]:
            return 200, {"runner_id": parts[2], "online": True}
        return not_found()

    def install_agent(self, request: Recorded) -> tuple[int, object]:
        bundle = bundle_part(request.headers.get("Content-Type", ""), request.body)
        if bundle is None:
            return 422, {"detail": "multipart part 'bundle' is required"}
        try:
            with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as tar:
                files = {m.name.removeprefix("./"): tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
            name = yaml.safe_load(files["config.yaml"])["name"]
        except Exception as error:
            return 400, {"error": {"code": "invalid_input", "message": f"invalid agent bundle: {error}"}}
        # Same identity and content addressing as Omnigent: same files = no-op, new files = version + 1.
        agent_id = hashlib.sha256(f"installed:local\0{name}".encode()).hexdigest()[:32]
        digest = hashlib.sha256(json.dumps({k: v.hex() for k, v in sorted(files.items())}).encode()).hexdigest()
        agent = self.agents.get(agent_id)
        if agent is None:
            agent = self.agents[agent_id] = {"id": agent_id, "object": "agent", "name": name, "version": 1, "harness": "claude-native", "files": {}}
        elif self.agent_digests[agent_id] != digest:
            agent["version"] += 1
        self.agent_digests[agent_id] = digest
        agent["files"] = {k: v.decode() for k, v in files.items()}
        return 200, agent


def make_handler(fake: FakeOmnigent):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _serve(self):
            url = urlsplit(self.path)
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            request = Recorded(self.command, url.path, parse_qs(url.query), dict(self.headers.items()), body)
            fake.requests.append(request)
            parts = url.path.strip("/").split("/")
            # A session's stream replays its scripted body (none by default) and ends.
            if self.command == "GET" and parts[:2] == ["v1", "sessions"] and parts[3:] == ["stream"] and (parts[2] in fake.streams or parts[2] in fake.sessions):
                with fake.once_lock:
                    once = "".join(fake.once.pop(parts[2], []))
                self._send(200, (fake.streams.get(parts[2], "") + once + "data: [DONE]\n\n").encode(), "text/event-stream")
                return
            status, payload = fake.handle(request)
            self._send(status, json.dumps(payload).encode(), "application/json")

        def _send(self, status: int, data: bytes, content_type: str):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_DELETE = _serve

        def log_message(self, *args):
            pass

    return Handler


if __name__ == "__main__":
    FakeOmnigent().start(int(sys.argv[1]))
    threading.Event().wait()
