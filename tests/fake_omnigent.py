"""Stand-in for an Omnigent server (0.20.0 API shapes), run in-process (`FakeOmnigent`) or as a script (`python fake_omnigent.py PORT`).

It records every request, keeps agents/projects/sessions in memory, and lets tests script responses:
`fake.script(method, path, status, body)` overrides a route; `fake.streams[session_id]` is the raw SSE body of its stream
(sent on every connection, then `[DONE]`). A message sent to a session becomes a user item and makes it `running`;
`fake.reply(session_id, text)` plays the agent: it ends the turn with an assistant message, makes the session `idle`
and queues the turn-end SSE event for the next stream connection only (`fake.once[session_id]`).

Real-Omnigent semantics mirrored (refs relative to the installed `omnigent/` package, 0.20.0):
- messages of claude-native sessions wait in `pending_inputs` until the TUI takes them (`fake.hold_inputs`, then
  `fake.consume`), are deduplicated by `data.stable_id` only while still pending, and come back as items with an id of
  their own; other harnesses persist them under the stable id (see `post_message`);
- an interrupt is acknowledged before it has any effect on `status` (`fake.interrupt_settles`, `fake.finish_interrupt`);
- resolving an unknown or already resolved elicitation is accepted (202); `fake.expire_elicitation` plays the 24 h expiry;
- item and session listing page with cursors, and an unknown cursor is a 400 `stale_cursor`;
- runners are tracked: their status says whether a launched runner is online (`fake.runners_come_online`);
- a turn may end with a null `response_id` (`fake.reply(..., response_id=None)`).
`fake.drop_response(method, path)` applies the next such request and then closes the connection without an answer
(an ambiguous failure for the client).
"""

import hashlib
import io
import json
import sys
import tarfile
import threading
import time
import uuid
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import yaml

HOST_ID = "79b01d85412c4fb184c685f96a7122f3"
KEEP = object()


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


def stale_cursor(cursor: str) -> tuple[int, dict]:
    # StaleCursorError -> 400 `stale_cursor` (omnigent/errors.py:320, 539-559; server/routes/_errors.py:49-58).
    return 400, {"error": {"code": "stale_cursor", "message": f"pagination cursor {cursor!r} no longer exists; restart the enumeration without it"}}


def make_pending_id(conversation_id: str, stable_id: str | None = None) -> str:
    """Same id as omnigent/runtime/pending_inputs.py:356-362."""
    identifier = uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent:pending-input:{conversation_id}:{stable_id}") if stable_id is not None else uuid.uuid4()
    return f"pending_{identifier.hex}"


def snapshot_inputs(session: dict) -> list[dict]:
    """Snapshot shape of the queued inputs: `pending_id` and `content` only (runtime/pending_inputs.py:920-950)."""
    return [{"pending_id": e["pending_id"], "content": e["content"]} for e in session.get("pending_inputs", [])]


def page(request, rows: list[dict], *, default_limit: int, default_order: str) -> tuple[int, dict]:
    """Keyset paging of `rows` (oldest first) as the conversation store does
    (stores/conversation_store/sqlalchemy_store.py:2310-2392): `after` is further in the sort order, `before` the other way."""
    query = {k: v[0] for k, v in request.query.items()}
    limit, order = int(query.get("limit", default_limit)), query.get("order", default_order)
    if not 1 <= limit <= 1000 or order not in ("asc", "desc"):
        return 422, {"detail": "invalid limit or order"}  # FastAPI Query(ge=1, le=1000, pattern=asc|desc)
    rows = rows if order == "asc" else rows[::-1]
    ids = [row["id"] for row in rows]
    for name in ("after", "before"):
        if query.get(name) and query[name] not in ids:
            return stale_cursor(query[name])
    if query.get("after"):
        rows = rows[ids.index(query["after"]) + 1 :]
    if query.get("before"):
        ids = [row["id"] for row in rows]
        rows = rows[: ids.index(query["before"])] if query["before"] in ids else []
    data = rows[:limit]
    return 200, {"object": "list", "data": data, "first_id": data[0]["id"] if data else None, "last_id": data[-1]["id"] if data else None, "has_more": len(rows) > limit}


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
        self.runners: dict[str, dict] = {}  # runner_id -> {session_id, online}
        self.hold_inputs: set[str] = set()  # sessions whose TUI does not take queued inputs yet
        self.interrupt_settles = True  # a delivered interrupt makes the session idle right after the ack
        self.runners_come_online = True  # a launched runner registers its tunnel
        self.dropped: set[tuple[str, str]] = set()
        self.server: ThreadingHTTPServer | None = None

    # --- Test helpers -----------------------------------------------------

    def script(self, method: str, path: str, status: int, body) -> None:
        self.overrides[(method, path)] = (status, body)

    def reply(self, session_id: str, text: str, *, response_id: str | None | object = KEEP) -> None:
        """End the turn with an assistant message. The turn-end `session.status` idle carries the turn's
        `resp_claude_*` id, or `response_id` (None: the Stop-edge id can be null, harnesses/claude_native/forwarder.py:250)."""
        item = {"id": "item_" + uuid.uuid4().hex, "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
        session = self.sessions[session_id]
        session["items"] = [*session.get("items", []), item]
        session["updated_at"] = time.time()
        rid = session.get("active_response_id") or "resp_claude_" + uuid.uuid4().hex
        self._settle(session_id, rid if response_id is KEEP else response_id)

    def _settle(self, session_id: str, response_id: str | None) -> None:
        # The active-response cache is dropped on a non-running status (server/routes/_sessions/helpers.py:4958).
        session = self.sessions[session_id]
        session["status"], session["active_response_id"] = "idle", None
        self._emit(session_id, "session.status", {"status": "idle", "response_id": response_id})

    def _emit(self, session_id: str, event: str, data) -> None:
        with self.once_lock:
            self.once.setdefault(session_id, []).append(sse(event, data))

    def consume(self, session_id: str) -> None:
        """The TUI takes the queued inputs: each is mirrored back as a user item and starts a turn."""
        self.hold_inputs.discard(session_id)
        session = self.sessions[session_id]
        pending, session["pending_inputs"] = session["pending_inputs"], []
        for entry in pending:
            self._mirror(session_id, entry["content"])

    def _mirror(self, session_id: str, content: list, item_id: str | None = None) -> str:
        # A native mirror keeps the forwarder's source-derived id, not the client stable id
        # (server/routes/_sessions/orchestration.py:3030-3047, 3117-3121).
        item = {"id": item_id or "item_" + uuid.uuid4().hex, "type": "message", "role": "user", "content": content}
        session = self.sessions[session_id]
        session["items"] = [*session.get("items", []), item]
        session["status"], session["active_response_id"] = "running", session.get("active_response_id") or "resp_claude_" + uuid.uuid4().hex
        session["updated_at"] = time.time()
        return item["id"]

    def finish_interrupt(self, session_id: str) -> None:
        """The runner edge after an interrupt: the session goes idle (no Stop hook, so no turn id)."""
        self._settle(session_id, None)

    def expire_elicitation(self, session_id: str, elicitation_id: str) -> None:
        """The 24 h wait ran out: the prompt leaves the snapshot with `reason: unanswered`
        (server/routes/_sessions/common.py:452, 524; server/routes/_sessions/orchestration.py:693)."""
        session = self.sessions[session_id]
        session["pending_elicitations"] = [e for e in session["pending_elicitations"] if e["elicitation_id"] != elicitation_id]
        self._emit(session_id, "response.elicitation_resolved", {"type": "response.elicitation_resolved", "elicitation_id": elicitation_id, "reason": "unanswered"})

    def drop_response(self, method: str, path: str) -> None:
        """Apply the next `method path` request, then close the connection without answering it."""
        self.dropped.add((method, path))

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
            runner_id = "runner_" + uuid.uuid4().hex
            self.runners[runner_id] = {"session_id": session_id, "online": True}
            self.sessions[session_id] = {
                "id": session_id, "status": "idle", "active_response_id": None, "runner_id": runner_id, "runner_online": True,
                "harness": "claude-native", "archived": False, "labels": {}, "created_at": time.time(), "updated_at": time.time(),
                "items": [], "pending_elicitations": [], "pending_inputs": [], **request.json,
            }
            return 201, self.sessions[session_id]
        if request.path == "/v1/sessions" and method == "GET":
            return self.list_sessions(request)
        if parts[:2] == ["v1", "sessions"] and len(parts) >= 3:
            session = self.sessions.get(parts[2])
            if session is None:
                return not_found()
            rest = parts[3:]
            if not rest and method == "GET":
                # include_items=false gives `items: []` (server/routes/sessions/routes_core.py:1584, 1598).
                items = session.get("items", [])[-100:] if request.query.get("include_items", ["true"])[0] == "true" else []
                return 200, {**session, "items": items, "pending_inputs": snapshot_inputs(session)}  # like Omnigent: the latest 100 items
            if not rest and method == "PATCH":
                session.update(request.json)
                return 200, session
            if rest == ["items"]:
                return page(request, session.get("items", []), default_limit=100, default_order="asc")  # routes_items.py:61-115
            if rest == ["events"] and request.json.get("type") == "interrupt":
                return self.interrupt(parts[2])
            if rest == ["events"]:
                return self.post_message(parts[2], request.json)
            if rest[:1] == ["elicitations"] and rest[2:] == ["resolve"]:
                # Always 202 `{"queued": false}`, also for an unknown or already resolved id, which is tombstoned
                # (server/routes/sessions/routes_elicitations.py:71-141; server/routes/_sessions/orchestration.py:2437-2466).
                session["pending_elicitations"] = [e for e in session["pending_elicitations"] if e["elicitation_id"] != rest[1]]
                return 202, {"queued": False}
            if rest == ["resources", "terminals"]:
                return 200, {"object": "list", "data": [{"id": "terminal_claude_main", "object": "session.resource", "type": "terminal"}]}
        if parts[:2] == ["v1", "hosts"] and parts[3:] == ["runners"]:
            runner_id = "runner_" + uuid.uuid4().hex
            session_id = request.json.get("session_id")
            self.runners[runner_id] = {"session_id": session_id, "online": self.runners_come_online}
            if session_id in self.sessions and self.runners_come_online:
                self.sessions[session_id] |= {"runner_id": runner_id, "runner_online": True}
            return 200, {"runner_id": runner_id, "status": "launching"}
        if parts[:2] == ["v1", "runners"] and parts[3:] == ["status"]:
            # `online` iff a tunnel is registered for the runner; unknown runners are offline (server/routes/runner_tunnel.py:295-326).
            return 200, {"runner_id": parts[2], "online": self.runners.get(parts[2], {}).get("online", False)}
        return not_found()

    def list_sessions(self, request: Recorded) -> tuple[int, object]:
        """`GET /v1/sessions`: newest first by default, archived hidden unless asked, filtered by agent; no label filter
        (server/routes/sessions/routes_core.py:1725-1743; stores/conversation_store/__init__.py:825-850)."""
        query = {k: v[0] for k, v in request.query.items()}
        rows = [
            {k: v for k, v in s.items() if k != "items"} | {"pending_inputs": snapshot_inputs(s)}
            for s in self.sessions.values()
            if query.get("include_archived", "false") == "true" or not s.get("archived")
            if query.get("agent_id") in (None, s.get("agent_id"))
        ]
        return page(request, rows, default_limit=20, default_order="desc")

    def post_message(self, session_id: str, event: dict) -> tuple[int, object]:
        session = self.sessions[session_id]
        content, stable_id = event["data"]["content"], event["data"].get("stable_id")
        if stable_id is not None and not (isinstance(stable_id, str) and len(stable_id) == 32 and all(c in "0123456789abcdef" for c in stable_id)):
            stable_id = None  # only 32 lowercase hex is honored (server/routes/_sessions/helpers.py:7596-7614)
        if session.get("harness") != "claude-native":
            # Persisted under the stable id; a retry is the same item (orchestration.py:6948-6960; sqlalchemy_store.py:2563).
            if stable_id is not None and any(item["id"] == stable_id for item in session.get("items", [])):
                return 200, {"queued": True, "item_id": stable_id}
            return 200, {"queued": True, "item_id": self._mirror(session_id, content, stable_id)}
        # claude-native: a retry is absorbed only while the first send is still queued (orchestration.py:7983-7997);
        # otherwise it is recorded as a pending input (orchestration.py:8010-8019) and acked with its pending id
        # (server/routes/sessions/routes_events.py:3385-3396).
        for entry in session["pending_inputs"]:
            if stable_id is not None and entry.get("stable_id") == stable_id:
                return 200, {"queued": True, "pending_id": entry["pending_id"]}
        entry = {"pending_id": make_pending_id(session_id, stable_id), "content": content, "stable_id": stable_id}
        if session_id in self.hold_inputs:
            session["pending_inputs"] = [*session["pending_inputs"], entry]
        else:
            self._mirror(session_id, content)
        return 200, {"queued": True, "pending_id": entry["pending_id"]}

    def interrupt(self, session_id: str) -> tuple[int, object, object]:
        """Acked `{"queued": false}` whatever happens; `session.interrupted` is published before the runner is reached.
        A delivered interrupt drops the queued inputs; the status changes only on the later runner edge
        (server/routes/sessions/routes_events.py:1720-1765; runner/app.py:4274-4282)."""
        session = self.sessions[session_id]
        self._emit(session_id, "session.interrupted", {"requested_at": time.time()})
        delivered = session.get("runner_online") is not False
        if delivered:
            session["pending_inputs"] = []
        settle = (lambda: self.finish_interrupt(session_id)) if delivered and self.interrupt_settles and session["status"] != "idle" else None
        return 200, {"queued": False}, settle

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
            status, payload, *after = fake.handle(request)
            if (self.command, url.path) in fake.dropped:
                fake.dropped.discard((self.command, url.path))
                self.close_connection = True  # applied, never answered
            else:
                self._send(status, json.dumps(payload).encode(), "application/json")
            if after and after[0] is not None:
                after[0]()  # effects that only follow the answer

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
