"""In-process publish/subscribe of state changes (MCP tools now; engine and UI writes later)."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    kind: str  # e.g. spec_submitted, plan_submitted, task_checked, criterion_set, card_submitted
    project: str
    plan: int  # Plan number within the Project
    card: str | None = None  # CARD-<kk>, for card events
    session: str | None = None  # Omnigent session that caused the change, if any
    data: dict = field(default_factory=dict)  # kind-specific details


class EventBus:
    """Thread-safe: events can be published from any thread; callbacks run in the publisher's thread."""

    def __init__(self) -> None:
        self._subscribers: list[Callable[[Event], None]] = []
        self._lock = threading.Lock()

    def subscribe(self, callback: Callable[[Event], None]) -> Callable[[], None]:
        """Call `callback` for every event published from now on; returns the unsubscribe function."""
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def publish(self, event: Event) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for callback in subscribers:
            # The change already happened: a failing subscriber must not fail the publisher.
            try:
                callback(event)
            except Exception:
                log.exception("Event subscriber failed on %s", event)

    def stream(self) -> AsyncIterator[Event]:
        """Subscribe now and return an async iterator over the events, for asyncio consumers (engine, UI stream).

        Must be called from the running event loop; closing the iterator unsubscribes.
        """
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Event] = asyncio.Queue()
        unsubscribe = self.subscribe(lambda event: loop.call_soon_threadsafe(queue.put_nowait, event))

        async def events() -> AsyncIterator[Event]:
            try:
                while True:
                    yield await queue.get()
            finally:
                unsubscribe()

        return events()
