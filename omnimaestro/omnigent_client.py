"""Async client for the Omnigent HTTP API (contract verified against Omnigent 0.20.0 in Phase 0)."""

import asyncio
import enum
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx2 as httpx

from omnimaestro.omnigent import OmnigentError

CLAUDE_HARNESS = "native-claude"  # key of a host's `configured_harnesses`
LABEL_KEY = "omnimaestro.key"  # session label naming what a session works on (see `session_key`)
PAGE_SIZE = 100
STALE_CURSOR_ATTEMPTS = 3  # full enumerations tried when a page cursor vanishes mid-walk (as Omnigent itself does)
# `error` items Omnigent persists right after a native user message the TUI never recorded (not delivered).
SKIPPED_CODES = ("native_prompt_not_recorded", "kiro_native_prompt_not_recorded")
TEXT_BLOCKS = ("input_text", "text", "output_text")
# Claude-native publishes a turn's Stop edge (idle) before its forwarder appends the final assistant message (seen live
# in Phase 14): a turn whose newest item is not an assistant message is over only if nothing lands within this many seconds.
TURN_SETTLE = 3.0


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
    """Text of a user message, its text blocks joined by newlines as Omnigent does (runtime/pending_inputs.py:984-996)."""
    if item.get("type") != "message" or item.get("role") != "user":
        return None
    parts = item.get("content") or []
    return "\n".join(part["text"] for part in parts if isinstance(part, dict) and part.get("type") in TEXT_BLOCKS and isinstance(part.get("text"), str))


@dataclass(frozen=True)
class Outgoing:
    """A message owed to a session. Every field is recorded before the first send: `after` is the session's newest
    item id read before it (None: the session had no item), so an earlier message with the same text never counts."""

    session_id: str
    text: str
    stable_id: str
    after: str | None

    @property
    def pending_id(self) -> str:
        return pending_id(self.session_id, self.stable_id)

    def renewed(self, after: str | None) -> "Outgoing":
        """The same message under a fresh stable id, to send after a confirmed interrupt of the session: Omnigent keeps
        the cancelled send in its index and absorbs any resend with the old stable id, never delivering it."""
        return replace(self, stable_id=new_stable_id(), after=after)


class Delivery(enum.Enum):
    DELIVERED = "delivered"  # among the items (and not reported as never recorded)
    PENDING = "pending"  # queued, or possibly still in the runner's buffer: the session is busy; check again later
    MISSING = "missing"  # not there, and the session is quiescent: (re)send it
    SENT = "sent"  # `ensure_message` just sent it
    ABSORBED = "absorbed"  # `ensure_message` sent it, but Omnigent swallowed it (an interrupt cancelled the first send): renew it


@dataclass(frozen=True)
class TurnEnd:
    """The turn answering a message is over; `failed` with Omnigent's `last_task_error` (e.g. `runner_disconnected`)."""

    failed: bool = False
    error: dict | None = None


@dataclass(frozen=True)
class Unrecorded:
    """Omnigent never recorded a sent message (e.g. a harness `error` item took its place); `error_code`: the code of
    the newest `error` item after the message's `after`, if any."""

    error_code: str | None = None


def quiescent(snapshot: dict) -> bool:
    """Nothing runs or waits: `idle` (or the sticky `failed`), no active response, no pending elicitation."""
    return interrupt_confirmed(snapshot) and not snapshot.get("pending_elicitations")


def interrupt_confirmed(snapshot: dict) -> bool:
    """The interrupt took effect: nothing runs any more (idle, or the terminal `failed`) and no response is active.
    The interrupt's HTTP answer and its `session.interrupted` event never prove it."""
    return snapshot.get("status") in ("idle", "failed") and not snapshot.get("active_response_id")


def _queued(snapshot: dict) -> set[str]:
    return {entry.get("pending_id") for entry in snapshot.get("pending_inputs") or [] if isinstance(entry, dict)}


def _unchanged(before: dict, after: dict) -> bool:
    """Two snapshots of a session show the same moment: nothing started, ended, queued or asked in between."""
    def state(snapshot: dict) -> tuple:
        asked = {e.get("elicitation_id") for e in snapshot.get("pending_elicitations") or [] if isinstance(e, dict)}
        return snapshot.get("status"), snapshot.get("active_response_id"), snapshot.get("updated_at"), _queued(snapshot), asked

    return state(before) == state(after)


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
    def __init__(self, base_url: str, *, timeout: float = 30.0, turn_settle: float = TURN_SETTLE):
        self.base_url = base_url.rstrip("/")
        self.turn_settle = turn_settle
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
                        # Omnigent stamps whole seconds: a session of the bound's own second is never cut off.
                        if created_after is not None and (row.get("created_at") or 0) < int(created_after):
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
        """Id of the session's newest item, None when it has none."""
        return (await self.list_items(session_id, limit=1, order="desc")).get("last_id")

    async def send_message(self, session_id: str, text: str, *, stable_id: str | None = None) -> dict:
        """Queue a user message (delivered after the current turn if the session is busy).

        `stable_id` (32 hex) names the send: a resend while Omnigent still indexes the first one is absorbed. Owed
        messages go through `Outgoing` and `ensure_message` instead.
        """
        data: dict[str, Any] = {"role": "user", "content": [{"type": "input_text", "text": text}]}
        if stable_id is not None:
            data["stable_id"] = stable_id
        return await self._request("POST", f"/v1/sessions/{session_id}/events", json={"type": "message", "data": data})

    async def prepare_message(self, session_id: str, text: str) -> Outgoing:
        """A new owed message, bound to the session's newest item; record it before `send_outgoing`."""
        return Outgoing(session_id, text, new_stable_id(), await self.last_item_id(session_id))

    async def renew_message(self, out: Outgoing) -> Outgoing:
        """`out` under a fresh stable id and bound, for a message still owed after a confirmed interrupt; record it before sending."""
        return out.renewed(await self.last_item_id(out.session_id))

    async def send_outgoing(self, out: Outgoing) -> dict:
        """The first send of a recorded message. Any later attempt goes through `ensure_message`."""
        return await self.send_message(out.session_id, out.text, stable_id=out.stable_id)

    async def _locate(self, out: Outgoing) -> tuple[bool, bool]:
        """(found, newer): whether the message is among the items after `out.after`, and whether any item follows it.

        It is the item persisted under its stable id or, since claude-native mirrors carry ids of their own, the newest
        user message with the same text. A user message followed by a `native_prompt_not_recorded` error never reached
        the agent: the pair is neither the message nor an item after it. Read from the newest item back.
        """
        for attempt in range(1, STALE_CURSOR_ATTEMPTS + 1):
            cursor, newer, pair = None, False, False
            try:
                while True:
                    page = await self.list_items(out.session_id, limit=PAGE_SIZE, after=cursor, order="desc")
                    for item in page.get("data") or []:
                        if out.after is not None and item.get("id") == out.after:
                            return False, newer
                        if item.get("type") == "error" and item.get("code") in SKIPPED_CODES:
                            pair = True  # the next (older) item is the message it reports
                            continue
                        if pair:
                            pair = False
                            continue
                        user_text = _user_text(item)
                        if item.get("id") == out.stable_id or (user_text is not None and _normalized(user_text) == _normalized(out.text)):
                            return True, newer
                        newer = True
                    if not page.get("has_more") or not page.get("data"):
                        return False, newer
                    cursor = page.get("last_id") or page["data"][-1]["id"]
            except OmnigentAPIError as error:
                if error.code != "stale_cursor" or attempt == STALE_CURSOR_ATTEMPTS:
                    raise
        raise AssertionError("unreachable")

    async def _snapshot(self, session_id: str) -> dict:
        return await self.get_session(session_id, include_items=False)

    async def delivery(self, out: Outgoing) -> Delivery:
        """Where the message stands: DELIVERED, PENDING (queued in `pending_inputs`, or the session is busy, so it may
        still sit in the runner's buffer: Omnigent forgets a queued input after 600 s but the runner keeps it) or MISSING.

        The snapshot is read again after the items: MISSING only if the session stayed quiescent and unchanged meanwhile.
        """
        before = await self._snapshot(out.session_id)
        if out.pending_id in _queued(before):
            return Delivery.PENDING
        if (await self._locate(out))[0]:
            return Delivery.DELIVERED
        if not quiescent(before) or not _unchanged(before, await self._snapshot(out.session_id)):
            return Delivery.PENDING
        return Delivery.MISSING

    async def ensure_message(self, out: Outgoing) -> Delivery:
        """Every attempt after the first: resend (same stable id) only when MISSING; else the state.

        A resend is SENT when it shows up queued or among the items right away. ABSORBED when it does not: Omnigent
        answered with the cancelled first send's entry, which an interrupt left in its index (hidden, never delivered);
        the caller must `renew_message`. Any failure is raised; calling again checks first, so an ambiguous failure
        (no answer, 5xx) never sends a delivered message twice.
        """
        state = await self.delivery(out)
        if state is not Delivery.MISSING:
            return state
        answer = await self.send_outgoing(out)
        if answer.get("pending_id") != out.pending_id:
            return Delivery.SENT  # persisted (non-native): `item_id`
        if out.pending_id in _queued(await self._snapshot(out.session_id)) or (await self._locate(out))[0]:
            return Delivery.SENT
        return Delivery.ABSORBED

    async def turn_end(self, out: Outgoing) -> TurnEnd | None:
        """The turn answering `out` (the engine's latest message to the session) as read from the snapshot, no SSE
        needed: None while it runs. Over when the session is quiescent, the message no longer queued and delivered, and
        either an item follows it (`failed` if the status is) or the runner disconnected under it. The snapshot is read
        again after the items and must not have changed (a turn may start between the two reads)."""
        snapshot = await self._snapshot(out.session_id)
        if out.pending_id in _queued(snapshot) or not quiescent(snapshot):
            return None
        found, newer = await self._locate(out)
        if not found or not _unchanged(snapshot, await self._snapshot(out.session_id)):
            return None
        failed = snapshot.get("status") == "failed"
        error = snapshot.get("last_task_error") if failed else None
        if newer:
            return TurnEnd(failed, error) if await self._answer_landed(out.session_id) else None
        # Without a newer item, `failed` may still be the previous turn's sticky status (before this turn's busy edge).
        return TurnEnd(True, error) if failed and (error or {}).get("code") == "runner_disconnected" else None

    async def unrecorded(self, out: Outgoing) -> Unrecorded | None:
        """Whether the sent `out` never made it into the session (SPEC-1-2 "Mensagem não gravada"): the session is
        quiescent, `out` is not queued nor among the items after its `after` (by stable id or text; an `error` item there
        is no answer to it), and the snapshot did not change across the items read. None otherwise."""
        snapshot = await self._snapshot(out.session_id)
        if out.pending_id in _queued(snapshot) or not quiescent(snapshot):
            return None
        if (await self._locate(out))[0] or not _unchanged(snapshot, await self._snapshot(out.session_id)):
            return None
        errors = [item for item in await self.list_all_items(out.session_id, after=out.after) if item.get("type") == "error"]
        return Unrecorded(errors[-1].get("code") if errors else None)

    async def _answer_landed(self, session_id: str) -> bool:
        """Whether the turn's final answer is among the items: the newest item is an assistant message, or nothing
        newer lands within `turn_settle` seconds (a turn ending on a tool output or an error has no answer to wait for)."""
        def newest(page: dict) -> dict:
            return (page.get("data") or [{}])[0]

        first = newest(await self.list_items(session_id, limit=1, order="desc"))
        if last_assistant_text([first]) is not None:
            return True
        await asyncio.sleep(self.turn_settle)
        again = newest(await self.list_items(session_id, limit=1, order="desc"))
        return again.get("id") == first.get("id") or last_assistant_text([again]) is not None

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

    async def clear_runner(self, session_id: str) -> dict:
        """Unbind the session's runner (`PATCH {runner_id: ""}`), so a new one can be launched for it."""
        return await self._request("PATCH", f"/v1/sessions/{session_id}", json={"runner_id": ""})

    async def retry_session(self, session_id: str) -> dict:
        """Reconnect or relaunch the session's runner, sending no transcript input (the supported relaunch):
        `{recovered, recovery: already_connected|runner_relaunched|native_terminal_ready}`; 503 `runner_unavailable`."""
        return await self._request("POST", f"/v1/sessions/{session_id}/events", json={"type": "retry_session"})

    async def relaunch_runner(self, host_id: str, session_id: str, workspace: Path) -> dict:
        """Clear the bound runner, then launch a new one (Omnigent refuses a launch while a runner is bound)."""
        await self.clear_runner(session_id)
        return await self.launch_runner(host_id, session_id, workspace)

    async def launch_runner(self, host_id: str, session_id: str, workspace: Path) -> dict:
        """`{runner_id, status: "launching"}`; poll `runner_status` until `online`. 400 while a runner is bound."""
        body = {"session_id": session_id, "workspace": str(Path(workspace).resolve(strict=True))}
        return await self._request("POST", f"/v1/hosts/{host_id}/runners", json=body)

    async def runner_status(self, runner_id: str) -> dict:
        return await self._request("GET", f"/v1/runners/{runner_id}/status")
