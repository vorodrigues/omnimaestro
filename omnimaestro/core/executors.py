"""Effect executors: the only code of the engine that talks to Omnigent, git and SMTP.

Executors never decide and never write the vault: each runs one effect and returns its result (or raises), which
the authority receives as a `Done` message. Blocking calls (git, SMTP) run in threads, so a slow effect never holds
the authority nor another effect.
"""

from __future__ import annotations

import asyncio
import logging

from omnimaestro.agents import OmnigentSetup
from omnimaestro.core.model import (
    Archive, Chat, Commit, DeliverAnswer, Effect, Observation, Observe, PrepareMessage, PreparePlan, RejectPlan, SendEmail, SendMessage, StartSession,
)
from omnimaestro.notifications import Notifier
from omnimaestro.omnigent_client import Delivery, OmnigentAPIError, OmnigentClient, session_key
from omnimaestro.registry import Registry
from omnimaestro.vault import allocate_plan_number

log = logging.getLogger(__name__)


class Executors:
    def __init__(self, registry: Registry, client: OmnigentClient, setup: OmnigentSetup, notifier: Notifier):
        self.registry = registry
        self.client = client
        self.setup = setup
        self.notifier = notifier
        # Messages owed by this process and not sent yet go out at once; any other (sent once, or owed before a
        # restart) is checked first, so a message that may have arrived is never sent twice.
        self.fresh: set[str] = set()

    async def run(self, effect: Effect):
        return await getattr(self, f"_{type(effect).__name__}")(effect)

    async def _PreparePlan(self, effect: PreparePlan):
        target, git = self.registry.projects[effect.project], self.registry.gits[effect.project]

        def prepare():
            number = allocate_plan_number(target.path)
            return number, git.create_plan_worktree(number)

        return await asyncio.to_thread(prepare)

    async def _StartSession(self, effect: StartSession) -> str:
        project, number, label = effect.key
        if project not in self.setup.project_ids:
            self.setup.project_ids[project] = await self.client.ensure_project(project)
        session = await self.client.create_session(
            agent_id=self.setup.agent_ids[effect.agent], project_id=self.setup.project_ids[project], host_id=self.setup.host_id,
            workspace=effect.workspace, title=effect.title, key=session_key(project, number, label),
        )
        return session["id"]

    async def _PrepareMessage(self, effect: PrepareMessage) -> str | None:
        return await self.client.last_item_id(effect.session_id)

    async def _SendMessage(self, effect: SendMessage):
        """Delivery.SENT/DELIVERED (done), PENDING (check again later) or the renewed Outgoing (absorbed: record it)."""
        out = effect.out
        if out.stable_id in self.fresh:
            self.fresh.discard(out.stable_id)
            await self.client.send_outgoing(out)
            return Delivery.SENT
        state = await self.client.ensure_message(out)
        if state is Delivery.ABSORBED:
            return await self.client.renew_message(out)
        return state

    async def _SendEmail(self, effect: SendEmail) -> None:
        await asyncio.to_thread(self.notifier.send_now, effect.notification)

    async def _Commit(self, effect: Commit) -> str | None:
        git = self.registry.gits[effect.vault.project]
        return await asyncio.to_thread(git.commit_vault, effect.vault, effect.transition, effect.card)

    async def _Observe(self, effect: Observe) -> Observation:
        try:
            snapshot = await self.client.get_session(effect.session_id, include_items=False)
        except OmnigentAPIError as error:
            if error.status == 404:
                return Observation(gone=True)
            raise
        if snapshot.get("archived"):
            return Observation(gone=True)
        if snapshot.get("runner_online") is False:
            try:  # reconnect or relaunch the runner, no transcript input; a dead one is found again at the next read
                await self.client.retry_session(effect.session_id)
            except OmnigentAPIError as error:
                log.warning("Session %s: relaunching its offline runner failed: %s", effect.session_id, error)
        elicitations = [e for e in snapshot.get("pending_elicitations") or [] if isinstance(e, dict) and e.get("elicitation_id")]
        turn = await self.client.turn_end(effect.last) if effect.last is not None and not elicitations else None
        return Observation(gone=False, elicitations=elicitations, turn=turn)

    async def _DeliverAnswer(self, effect: DeliverAnswer) -> str:
        """`delivered`, `pending` (answered, still in the snapshot: check again) or `expired` (Omnigent no longer has it)."""
        answer = effect.answer
        try:
            sent = await self.client.answer_elicitation(answer.session_id, answer.elicitation_id, answer.content, action=answer.action)
            if not sent:
                return "expired"
            return "pending" if await self.client.elicitation_pending(answer.session_id, answer.elicitation_id) else "delivered"
        except OmnigentAPIError as error:
            if error.status == 404:
                return "expired"
            raise

    async def _Archive(self, effect: Archive) -> None:
        try:
            await self.client.archive_session(effect.session_id)
        except OmnigentAPIError as error:
            if error.status != 404:
                raise

    async def _RejectPlan(self, effect: RejectPlan) -> list[str]:
        project, number = effect.plan
        sessions = list(effect.sessions)
        for session in sessions:
            try:
                await self.client.archive_session(session)
            except OmnigentAPIError as error:
                if error.status != 404:  # an already deleted session is fine; anything else is retried
                    raise
        await asyncio.to_thread(self.registry.gits[project].reject_plan, effect.vault)
        return sessions

    async def _Chat(self, effect: Chat) -> str:
        await self.client.send_message(effect.session_id, effect.text)
        return effect.session_id

