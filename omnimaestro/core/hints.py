"""SSE hint listener: each followed session's stream only tells the authority to read that session again.

The stream has no replay, so every (re)connection is a hint too (events may have been missed meanwhile). Decisions
come only from the snapshot read by the `Observe` effect.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from omnimaestro.omnigent_client import OmnigentAPIError, OmnigentClient

log = logging.getLogger(__name__)

# Events worth a new read: status edges, questions asked or resolved, an input taken by the agent.
HINT_EVENTS = ("session.status", "response.elicitation_request", "response.elicitation_resolved", "session.input.consumed", "session.interrupted")


class HintListener:
    def __init__(self, client: OmnigentClient, hint: Callable[[str], None], *, reconnect_delay: float = 1.0, idle_timeout: float = 300.0):
        self.client = client
        self.hint = hint
        self.reconnect_delay = reconnect_delay
        self.idle_timeout = idle_timeout
        self._tasks: dict[str, asyncio.Task] = {}

    @property
    def watching(self) -> set[str]:
        return set(self._tasks)

    def follow(self, sessions: set[str]) -> None:
        """Follow exactly `sessions` from now on."""
        for session in set(self._tasks) - sessions:
            self._tasks.pop(session).cancel()
        for session in sessions:
            task = self._tasks.get(session)
            if task is None or task.done():
                self._tasks[session] = asyncio.create_task(self._follow(session), name=f"hints-{session}")

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _follow(self, session: str) -> None:
        while True:
            self.hint(session)
            try:
                async for event in self.client.stream(session, idle_timeout=self.idle_timeout):
                    if event.event in HINT_EVENTS:
                        self.hint(session)
            except OmnigentAPIError as error:
                if error.status == 404:
                    self.hint(session)  # the read finds it gone
                    return
                log.debug("Hints of session %s: %s", session, error)
            except Exception as error:  # a broken stream is only a lost hint: reconnect
                log.debug("Hints of session %s: %s", session, error)
            await asyncio.sleep(self.reconnect_delay)
