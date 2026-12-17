"""Async client for the Omnigent HTTP API (contract verified against Omnigent 0.20.0 in Phase 0)."""

import json
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2 as httpx

from omnimaestro.omnigent import OmnigentError

CLAUDE_HARNESS = "native-claude"  # key of a host's `configured_harnesses`
LABEL_KEY = "omnimaestro.key"  # session label naming what a session works on (see `session_key`)
PAGE_SIZE = 100
STALE_CURSOR_ATTEMPTS = 3  # full enumerations tried when a page cursor vanishes mid-walk (as Omnigent itself does)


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


def session_key(project: str, plan: int, card: str) -> str:
    """`omnimaestro.key` label value: `<project>/PLAN-<nnn>/<SPEC|PLAN|CARD-kk>`."""
    return f"{project}/PLAN-{plan:03d}/{card}"


def new_stable_id() -> str:
    """A client message id as Omnigent honors it: 32 lowercase hex."""
    return uuid.uuid4().hex


def pending_id(session_id: str, stable_id: str) -> str:
    """The `pending_inputs` id Omnigent gives a message sent with `stable_id` (omnigent/runtime/pending_inputs.py:356-362)."""
    return "pending_" + uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent:pending-input:{session_id}:{stable_id}").hex


def _normalized(text: str) -> str:
    return " ".join(text.split())  # whitespace collapsed, as Omnigent matches native mirrors to queued inputs


def _user_text(item: dict) -> str | None:
    if item.get("type") != "message" or item.get("role") != "user":
        return None
    return "".join(part.get("text", "") for part in item.get("content") or [] if isinstance(part, dict))


def snapshot_idle(snapshot: dict) -> bool:
    """No turn runs: `status` idle and no active response."""
    return snapshot.get("status") == "idle" and not snapshot.get("active_response_id")


def interrupt_confirmed(snapshot: dict) -> bool:
    """The interrupt took effect: nothing runs any more (idle, or the terminal `failed`) and no response is active.
    The interrupt's HTTP answer and its `session.interrupted` event never prove it."""
    return snapshot.get("status") in ("idle", "failed") and not snapshot.get("active_response_id")


def turn_settled(snapshot: dict, pending_ids: Iterable[str] = ()) -> bool:
    """The snapshot half of the turn-end predicate: idle, no active response, none of `pending_ids` still queued
    in `pending_inputs`, and no pending elicitation."""
    return snapshot_idle(snapshot) and not snapshot.get("pending_elicitations") and _queued(snapshot).isdisjoint(pending_ids)


def _queued(snapshot: dict) -> set[str]:
    return {entry.get("pending_id") for entry in snapshot.get("pending_inputs") or [] if isinstance(entry, dict)}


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
        self, *, agent_id: str, project_id: str, host_id: str, workspace: Path, title: str, key: str | None = None, **optional: Any
    ) -> dict:
        """Create a session; `key` sets the `omnimaestro.key` label (see `session_key`); `optional` takes e.g.
        `model_override`, `reasoning_effort`, `labels`, `initial_items`. Not idempotent: a retried create is a new session."""
        # Omnigent requires an absolute, existing realpath (macOS: /tmp -> /private/tmp).
        body = {
            "agent_id": agent_id,
            "project_id": project_id,
            "host_id": host_id,
            "workspace": str(Path(workspace).expanduser().resolve(strict=True)),
            "title": title,
            **optional,
        }
        if key is not None:
            body["labels"] = {**(optional.get("labels") or {}), LABEL_KEY: key}
        return await self._request("POST", "/v1/sessions", json=body)

    async def list_sessions(
        self, *, agent_id: str | None = None, include_archived: bool = False, limit: int = PAGE_SIZE, after: str | None = None, order: str = "desc"
    ) -> dict:
        """One page of sessions by creation time: `{data, has_more, first_id, last_id}`; each item carries `labels`."""
        params = {"limit": limit, "order": order, "sort_by": "created_at", "include_archived": str(include_archived).lower()}
        params |= {k: v for k, v in (("agent_id", agent_id), ("after", after)) if v}
        return await self._request("GET", "/v1/sessions", params=params)

    async def find_sessions(
        self, key: str, *, agent_id: str | None = None, include_archived: bool = False, created_after: float | None = None
    ) -> list[dict]:
        """Sessions labelled `omnimaestro.key` = `key`, newest first. Omnigent cannot filter by label, so every page is
        read, back to the first session created before `created_after` (epoch seconds) when given."""
        for attempt in range(1, STALE_CURSOR_ATTEMPTS + 1):
            found, after = [], None
            try:
                while True:
                    page = await self.list_sessions(agent_id=agent_id, include_archived=include_archived, after=after)
                    for row in page.get("data") or []:
                        if created_after is not None and (row.get("created_at") or 0) < created_after:
                            return found
                        if (row.get("labels") or {}).get(LABEL_KEY) == key:
                            found.append(row)
                    if not page.get("has_more") or not page.get("data"):
                        return found
                    after = page.get("last_id") or page["data"][-1]["id"]
            except OmnigentAPIError as error:
                if error.code != "stale_cursor" or attempt == STALE_CURSOR_ATTEMPTS:
                    raise
        raise AssertionError("unreachable")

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

    async def list_all_items(self, session_id: str, *, after: str | None = None, order: str = "asc", page_size: int = PAGE_SIZE) -> list[dict]:
        """Every item of the session (after the item `after`, when given), in `order`, read page by page.

        A page cursor that vanishes mid-walk (400 `stale_cursor`) restarts the walk; a stale `after` is raised.
        """
        for attempt in range(1, STALE_CURSOR_ATTEMPTS + 1):
            items, cursor = [], after
            try:
                while True:
                    page = await self.list_items(session_id, limit=page_size, after=cursor, order=order)
                    items += page.get("data") or []
                    if not page.get("has_more") or not page.get("data"):
                        return items
                    cursor = page.get("last_id") or items[-1]["id"]
            except OmnigentAPIError as error:
                if error.code != "stale_cursor" or cursor == after or attempt == STALE_CURSOR_ATTEMPTS:
                    raise
        raise AssertionError("unreachable")

    async def last_item_id(self, session_id: str) -> str | None:
        """Id of the session's newest item (the `after` bound of a message about to be sent), None when it has none."""
        return (await self.list_items(session_id, limit=1, order="desc")).get("last_id")

    async def send_message(self, session_id: str, text: str, *, stable_id: str | None = None) -> dict:
        """Queue a user message (delivered after the current turn if the session is busy).

        `stable_id` (32 hex, see `new_stable_id`) names the send: a retry while the first send is still queued is
        absorbed by Omnigent. Once taken by the agent it is not (claude-native), so retry with `ensure_message`.
        """
        data: dict[str, Any] = {"role": "user", "content": [{"type": "input_text", "text": text}]}
        if stable_id is not None:
            data["stable_id"] = stable_id
        return await self._request("POST", f"/v1/sessions/{session_id}/events", json={"type": "message", "data": data})

    async def _locate(self, session_id: str, stable_id: str, text: str | None, after: str | None) -> tuple[bool, bool]:
        """(found, newer): whether the message is among the items, and whether any item follows it.

        It is the item persisted under `stable_id` or, since claude-native mirrors carry ids of their own, the newest
        user message with the same text that comes after the item `after` (or anywhere, without `after`). Read from the
        newest item back; a stale `after` reads the whole history.
        """
        for attempt in range(1, STALE_CURSOR_ATTEMPTS + 1):
            cursor, newer = None, False
            try:
                while True:
                    page = await self.list_items(session_id, limit=PAGE_SIZE, after=cursor, order="desc")
                    for item in page.get("data") or []:
                        if after is not None and item.get("id") == after:
                            return False, newer
                        user_text = _user_text(item)
                        if item.get("id") == stable_id or (text is not None and user_text is not None and _normalized(user_text) == _normalized(text)):
                            return True, newer
                        newer = True
                    if not page.get("has_more") or not page.get("data"):
                        return False, newer
                    cursor = page.get("last_id") or page["data"][-1]["id"]
            except OmnigentAPIError as error:
                if error.code != "stale_cursor" or attempt == STALE_CURSOR_ATTEMPTS:
                    raise
        raise AssertionError("unreachable")

    async def message_delivered(self, session_id: str, stable_id: str, *, text: str | None = None, after: str | None = None) -> bool:
        """Whether the message sent with `stable_id` reached the session: still queued in `pending_inputs`, or among
        the items (see `_locate`; give `text`, and `after` when the same text may have been sent before)."""
        snapshot = await self.get_session(session_id, include_items=False)
        if pending_id(session_id, stable_id) in _queued(snapshot):
            return True
        return (await self._locate(session_id, stable_id, text, after))[0]

    async def ensure_message(self, session_id: str, text: str, stable_id: str, *, after: str | None = None) -> bool:
        """Deliver the message at least once: sent (with `stable_id`) unless it already reached the session.

        Returns True when sent now, False when it had already arrived. Any failure is raised; calling again checks
        first, so an ambiguous failure (no answer, 5xx) never sends a delivered message twice.
        """
        if await self.message_delivered(session_id, stable_id, text=text, after=after):
            return False
        await self.send_message(session_id, text, stable_id=stable_id)
        return True

    async def turn_ended(self, session_id: str, stable_id: str, *, text: str | None = None, after: str | None = None) -> bool:
        """The turn answering the message sent with `stable_id` is over, read from the snapshot (no SSE needed):
        idle, no active response, the message no longer queued, no pending elicitation, and an item after the message."""
        snapshot = await self.get_session(session_id, include_items=False)
        if not turn_settled(snapshot, [pending_id(session_id, stable_id)]):
            return False
        found, newer = await self._locate(session_id, stable_id, text, after)
        return found and newer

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
        """Ask Omnigent to cancel the session's active turn. Always acked `{"queued": false}`, delivered or not:
        confirm with `interrupt_settled`."""
        return await self._request("POST", f"/v1/sessions/{session_id}/events", json={"type": "interrupt"})

    async def interrupt_settled(self, session_id: str) -> bool:
        """Whether the session runs nothing any more (see `interrupt_confirmed`); a deleted session runs nothing."""
        try:
            return interrupt_confirmed(await self.get_session(session_id, include_items=False))
        except OmnigentAPIError as error:
            if error.status == 404:
                return True
            raise

    async def archive_session(self, session_id: str) -> dict:
        return await self._request("PATCH", f"/v1/sessions/{session_id}", json={"archived": True})

    # --- Elicitations (AskUserQuestion and tool approvals) -----------------

    async def pending_elicitations(self, session_id: str) -> list[dict]:
        return (await self.get_session(session_id, include_items=False)).get("pending_elicitations") or []

    async def resolve_elicitation(
        self, session_id: str, elicitation_id: str, content: dict | None = None, *, action: str = "accept"
    ) -> bool:
        """Answer an elicitation; `content` maps each question text to a label/free text (list if multiSelect).

        Omnigent accepts (202) any id, also an unknown or already resolved one, so True never means it was pending;
        False is a 404 (the session is gone) or 409. Use `answer_elicitation` and `elicitation_pending` instead.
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

    async def elicitation_pending(self, session_id: str, elicitation_id: str) -> bool:
        """Whether the elicitation is still in the snapshot; an answer counts as delivered once it is not."""
        return any(e.get("elicitation_id") == elicitation_id for e in await self.pending_elicitations(session_id))

    async def answer_elicitation(
        self, session_id: str, elicitation_id: str, content: dict | None = None, *, action: str = "accept"
    ) -> bool:
        """Answer the elicitation only if the snapshot still has it; returns whether the answer was sent."""
        if not await self.elicitation_pending(session_id, elicitation_id):
            return False
        return await self.resolve_elicitation(session_id, elicitation_id, content, action=action)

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
