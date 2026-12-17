"""Follows Omnigent sessions and reports their elicitations (and turn ends) to async callbacks.

The SSE stream has no replay, so every (re)connection first reconciles with the session snapshot
(`pending_elicitations`). Each elicitation is reported once, however often it is seen again, and
its disappearance from the snapshot or a `response.elicitation_resolved` reports it resolved.

Turn ends come from the SSE `session.status` idle event and, since that event is lost while the stream
is down, from a (re)connection snapshot that is idle when the session was last seen busy (or never
seen). The same turn end can therefore be reported more than once: `on_turn_end` must be idempotent.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from omnimaestro.omnigent import OmnigentError
from omnimaestro.omnigent_client import OmnigentAPIError, OmnigentClient, StreamEvent

log = logging.getLogger(__name__)

# (session_id, {"elicitation_id", "params"}) / (session_id, elicitation_id) / (session_id)
OnElicitation = Callable[[str, dict], Awaitable[None]]
OnResolved = Callable[[str, str], Awaitable[None]]
OnTurnEnd = Callable[[str], Awaitable[None]]


class SessionWatcher:
    def __init__(
        self,
        client: OmnigentClient,
        *,
        on_elicitation: OnElicitation,
        on_resolved: OnResolved,
        on_turn_end: OnTurnEnd | None = None,
        reconnect_delay: float = 1.0,
        idle_timeout: float = 300.0,
    ):
        self.client = client
        self.on_elicitation = on_elicitation
        self.on_resolved = on_resolved
        self.on_turn_end = on_turn_end
        self.reconnect_delay = reconnect_delay
        self.idle_timeout = idle_timeout  # a silent stream is reopened (and the snapshot read again)
        self._tasks: dict[str, asyncio.Task] = {}

    @property
    def watching(self) -> set[str]:
        return set(self._tasks)

    def watch(self, session_id: str) -> None:
        """Start following `session_id` (idempotent; a watch that ended is started again). Must be called from the running event loop."""
        task = self._tasks.get(session_id)
        if task is None or task.done():
            self._tasks[session_id] = asyncio.create_task(self._follow(session_id), name=f"watch-{session_id}")

    def unwatch(self, session_id: str) -> None:
        task = self._tasks.pop(session_id, None)
        if task is not None:
            task.cancel()

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _call(self, callback, *args) -> None:
        # A failing callback must not stop the watch.
        try:
            await callback(*args)
        except Exception:
            log.exception("Session watcher callback %s%r failed", getattr(callback, "__name__", callback), args)

    async def _follow(self, session_id: str) -> None:
        seen: set[str] = set()  # every elicitation ever reported
        pending: set[str] = set()  # reported and not resolved yet

        async def requested(elicitation: dict) -> None:
            eid = elicitation["elicitation_id"]
            if eid not in seen:
                seen.add(eid)
                pending.add(eid)
                await self._call(self.on_elicitation, session_id, {"elicitation_id": eid, "params": elicitation.get("params") or {}})

        async def resolved(eid: str) -> None:
            if eid in pending:
                pending.discard(eid)
                await self._call(self.on_resolved, session_id, eid)

        idle = None  # last known status: None until first seen
        while True:
            try:
                snapshot = await self.client.get_session(session_id, include_items=False)
                live = snapshot.get("pending_elicitations") or []
                for eid in pending - {e["elicitation_id"] for e in live}:
                    await resolved(eid)
                for elicitation in live:
                    await requested(elicitation)
                was_idle, idle = idle, snapshot.get("status") == "idle"
                if idle and was_idle is not True and self.on_turn_end is not None:
                    await self._call(self.on_turn_end, session_id)
                async for event in self.client.stream(session_id, idle_timeout=self.idle_timeout):
                    try:  # one malformed event is skipped, never the end of the watch
                        if event.event == "session.status" and isinstance(event.data, dict):
                            idle = event.data.get("status") == "idle"
                        await self._dispatch(session_id, event, requested, resolved)
                    except Exception:
                        log.exception("Session %s: skipping the malformed event %r", session_id, event)
            except OmnigentAPIError as error:
                if error.status == 404:
                    log.warning("Session %s no longer exists in Omnigent; not watching it anymore", session_id)
                    self._tasks.pop(session_id, None)
                    return
                log.warning("Watching session %s failed: %s", session_id, error)
            except OmnigentError as error:
                log.warning("Watching session %s failed: %s", session_id, error)
            except Exception:
                log.exception("Watching session %s failed unexpectedly; reconnecting", session_id)
            await asyncio.sleep(self.reconnect_delay)

    async def _dispatch(self, session_id: str, event: StreamEvent, requested, resolved) -> None:
        if event.event == "response.elicitation_request":
            await requested(event.data)
        elif event.event == "response.elicitation_resolved":
            await resolved(event.data["elicitation_id"])
        elif event.is_turn_end and self.on_turn_end is not None:
            await self._call(self.on_turn_end, session_id)
