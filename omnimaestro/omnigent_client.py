"""Async client for the Omnigent HTTP API (contract verified against Omnigent 0.20.0 in Phase 0)."""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2 as httpx

from omnimaestro.omnigent import OmnigentError

CLAUDE_HARNESS = "native-claude"  # key of a host's `configured_harnesses`


class OmnigentAPIError(OmnigentError):
    """Non-2xx answer from Omnigent; `body` is the parsed JSON (or raw text)."""

    def __init__(self, method: str, path: str, status: int, body: Any):
        self.method, self.path, self.status, self.body = method, path, status, body
        super().__init__(f"Omnigent {method} {path} failed with {status}: {body}")

    @property
    def code(self) -> str | None:
        """Omnigent error code, e.g. `already_exists`, `agent_in_use`, `not_found`."""
        error = self.body.get("error") if isinstance(self.body, dict) else None
        return error.get("code") if isinstance(error, dict) else None


@dataclass(frozen=True)
class StreamEvent:
    event: str  # SSE `event:` line, e.g. `session.status`, `response.output_item.done`
    data: Any  # decoded JSON of the `data:` lines

    @property
    def is_turn_end(self) -> bool:
        """`session.status` idle for a Claude response marks the end of an agent turn."""
        return (
            self.event == "session.status"
            and isinstance(self.data, dict)
            and self.data.get("status") == "idle"
            and str(self.data.get("response_id") or "").startswith("resp_claude_")
        )


def last_assistant_text(items: list[dict]) -> str | None:
    """`output_text` of the last assistant `message` item (the final answer of a turn)."""
    for item in reversed(items):
        if item.get("type") == "message" and item.get("role") == "assistant":
            texts = [part.get("text", "") for part in item.get("content", []) if part.get("type") == "output_text"]
            if texts:
                return "".join(texts)
    return None


def _body(response: httpx.Response) -> Any:
    try:
        return response.json() if response.content else None
    except ValueError:
        return response.text


class OmnigentClient:
    def __init__(self, base_url: str, *, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(base_url=self.base_url, timeout=timeout)

    async def __aenter__(self) -> "OmnigentClient":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> Any:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.TransportError as error:
            raise OmnigentError(f"Omnigent {method} {path} failed: {error!r}") from error
        if response.is_success:
            return _body(response)
        raise OmnigentAPIError(method, path, response.status_code, _body(response))

    # --- Server -----------------------------------------------------------

    async def health(self) -> bool:
        try:
            await self._request("GET", "/health")
        except OmnigentError:
            return False
        return True

    async def info(self) -> dict:
        return await self._request("GET", "/v1/info")

    async def hosts(self) -> list[dict]:
        return (await self._request("GET", "/v1/hosts"))["hosts"]

    async def online_host_id(self) -> str | None:
        """An online host with Claude Code configured, or None."""
        for host in await self.hosts():
            if host.get("status") == "online" and host.get("configured_harnesses", {}).get(CLAUDE_HARNESS) is True:
                return host["host_id"]
        return None

    def web_url(self, session_id: str) -> str:
        return f"{self.base_url}/c/{session_id}"

    # --- Agents -----------------------------------------------------------

    async def install_agent(self, bundle: bytes) -> dict:
        """Install or update a user agent from a `.tar.gz` bundle (same content = no-op)."""
        files = {"bundle": ("bundle.tar.gz", bundle, "application/gzip")}
        return await self._request("POST", "/v1/agents", files=files)

    async def list_agents(self) -> list[dict]:
        return (await self._request("GET", "/v1/agents", params={"scope": "user", "limit": 50}))["data"]

    async def get_agent(self, agent_id: str) -> dict:
        return await self._request("GET", f"/v1/agents/{agent_id}")

    # --- Projects ---------------------------------------------------------

    async def list_projects(self) -> list[dict]:
        return (await self._request("GET", "/v1/projects"))["data"]

    async def ensure_project(self, name: str) -> str:
        """Id of the Omnigent project named `name`, created if missing."""
        for project in await self.list_projects():
            if project["name"] == name:
                return project["id"]
        return (await self._request("POST", "/v1/projects", json={"name": name}))["id"]

    # --- Sessions ---------------------------------------------------------

    async def create_session(
        self, *, agent_id: str, project_id: str, host_id: str, workspace: Path, title: str, **optional: Any
    ) -> dict:
        """Create a session; `optional` takes e.g. `model_override`, `reasoning_effort`, `labels`, `initial_items`."""
        # Omnigent requires an absolute, existing realpath (macOS: /tmp -> /private/tmp).
        body = {
            "agent_id": agent_id,
            "project_id": project_id,
            "host_id": host_id,
            "workspace": str(Path(workspace).expanduser().resolve(strict=True)),
            "title": title,
            **optional,
        }
        return await self._request("POST", "/v1/sessions", json=body)

    async def get_session(self, session_id: str, *, include_items: bool = True) -> dict:
        """Snapshot: status, items, pending_elicitations, pending_inputs, runner_online..."""
        params = {"include_items": str(include_items).lower()}
        return await self._request("GET", f"/v1/sessions/{session_id}", params=params)

    async def list_items(
        self, session_id: str, *, limit: int = 100, after: str | None = None, before: str | None = None, order: str = "asc"
    ) -> dict:
        """One page of session items: `{data, has_more, first_id, last_id}`."""
        params = {"limit": limit, "order": order} | {k: v for k, v in (("after", after), ("before", before)) if v}
        return await self._request("GET", f"/v1/sessions/{session_id}/items", params=params)

    async def send_message(self, session_id: str, text: str) -> dict:
        """Queue a user message (delivered after the current turn if the session is busy)."""
        event = {"type": "message", "data": {"role": "user", "content": [{"type": "input_text", "text": text}]}}
        return await self._request("POST", f"/v1/sessions/{session_id}/events", json=event)

    async def stream(self, session_id: str, *, idle_timeout: float | None = None) -> AsyncIterator[StreamEvent]:
        """Live SSE events of a session (no replay; reconcile with `get_session`). Ends on `[DONE]` or close; a stream
        silent for `idle_timeout` seconds raises OmnigentError (the caller reconnects and re-snapshots)."""
        path = f"/v1/sessions/{session_id}/stream"
        try:
            async with self._http.stream("GET", path, timeout=httpx.Timeout(None, connect=10.0, read=idle_timeout)) as response:
                if not response.is_success:
                    await response.aread()
                    raise OmnigentAPIError("GET", path, response.status_code, _body(response))
                event, data = "message", []
                async for line in response.aiter_lines():
                    if line == "":
                        if data:
                            payload = "\n".join(data)
                            if payload == "[DONE]":
                                return
                            try:
                                decoded = json.loads(payload)
                            except ValueError:
                                decoded = None  # a malformed event is skipped, never the end of the stream
                            if decoded is not None:
                                yield StreamEvent(event, decoded)
                        event, data = "message", []
                    elif line.startswith(":"):
                        continue  # SSE comment
                    else:
                        field, _, value = line.partition(":")
                        value = value[1:] if value.startswith(" ") else value
                        if field == "event":
                            event = value
                        elif field == "data":
                            data.append(value)
        except httpx.TransportError as error:
            raise OmnigentError(f"Omnigent GET {path} failed: {error!r}") from error

    async def interrupt(self, session_id: str) -> dict:
        """Cancel the session's active turn, if any (Omnigent publishes `session.interrupted`)."""
        return await self._request("POST", f"/v1/sessions/{session_id}/events", json={"type": "interrupt"})

    async def archive_session(self, session_id: str) -> dict:
        return await self._request("PATCH", f"/v1/sessions/{session_id}", json={"archived": True})

    # --- Elicitations (AskUserQuestion and tool approvals) -----------------

    async def pending_elicitations(self, session_id: str) -> list[dict]:
        return (await self.get_session(session_id, include_items=False)).get("pending_elicitations") or []

    async def resolve_elicitation(
        self, session_id: str, elicitation_id: str, content: dict | None = None, *, action: str = "accept"
    ) -> bool:
        """Answer an elicitation; `content` maps each question text to a label/free text (list if multiSelect).

        Returns False when it was already resolved (404/409), which is benign.
        """
        body = {"action": action} | ({"content": content} if content is not None else {})
        path = f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve"
        try:
            await self._request("POST", path, json=body)
        except OmnigentAPIError as error:
            if error.status in (404, 409):
                return False
            raise
        return True

    # --- Terminal ---------------------------------------------------------

    async def list_terminals(self, session_id: str) -> list[dict]:
        return (await self._request("GET", f"/v1/sessions/{session_id}/resources/terminals"))["data"]

    def terminal_attach_url(self, session_id: str, terminal_id: str, *, read_only: bool = True) -> str:
        """WebSocket URL: binary ANSI frames out (repaint first); text `{"type":"resize","cols","rows"}` in."""
        ws = "ws" + self.base_url.removeprefix("http")
        return f"{ws}/v1/sessions/{session_id}/resources/terminals/{terminal_id}/attach?read_only={str(read_only).lower()}"

    # --- Runners (relaunch for a session whose runner is offline) ----------

    async def launch_runner(self, host_id: str, session_id: str, workspace: Path) -> dict:
        """`{runner_id, status: "launching"}`; poll `runner_status` until `online`."""
        body = {"session_id": session_id, "workspace": str(Path(workspace).resolve(strict=True))}
        return await self._request("POST", f"/v1/hosts/{host_id}/runners", json=body)

    async def runner_status(self, runner_id: str) -> dict:
        return await self._request("GET", f"/v1/runners/{runner_id}/status")
