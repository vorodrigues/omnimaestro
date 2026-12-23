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
    Archive, Chat, Commit, DeliverAnswer, Effect, Interrupt, Merge, MergePullRequest, Observation, Observe, PrepareMessage, PreparePlan, Publish,
    Published, RejectPlan, SendEmail, SendMessage, StartSession,
)
from omnimaestro.notifications import Notifier
from omnimaestro.omnigent_client import (
    Delivery, OmnigentAPIError, OmnigentClient, Outgoing, _normalized, _user_text, last_assistant_text, session_key,
)
from omnimaestro.pr_state import pull_request_view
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
        self.archived: set[str] = set()  # sessions this process archived or is archiving: never adopted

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
        if label.startswith("CARD-"):
            await asyncio.to_thread(self.registry.gits[project].create_card_worktree, number, label)
        if project not in self.setup.project_ids:
            self.setup.project_ids[project] = await self.client.ensure_project(project)
        agent_id, key = self.setup.agent_ids[effect.agent], session_key(project, number, label)
        found = await self.client.find_sessions(key, agent_id=agent_id, created_after=effect.since)
        orphans = [row["id"] for row in found if row["id"] not in effect.known and row["id"] not in self.archived]
        if orphans:  # newest first: adopt it (it never got a message), archive the others
            for orphan in orphans[1:]:
                await self._Archive(Archive(orphan))
            log.warning("Session %s labelled %s was never recorded; adopted", orphans[0], key)
            return orphans[0]
        session = await self.client.create_session(
            agent_id=agent_id, project_id=self.setup.project_ids[project], host_id=self.setup.host_id,
            workspace=effect.workspace, title=effect.title, key=key,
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
        observation = Observation(gone=False, elicitations=elicitations, turn=turn)
        if turn is None and effect.last is not None and not elicitations:
            observation.unrecorded = await self.client.unrecorded(effect.last)
        if turn is not None and effect.texts:
            observation.texts, observation.chatted = await self._answer_to(effect.last)
        return observation

    async def _answer_to(self, out: Outgoing) -> tuple[list[str], bool]:
        """The agent texts after the engine message `out` (paged items, never the snapshot window), and whether a user
        message (a chat) came after it."""
        items = await self.client.list_all_items(out.session_id, after=out.after)

        def ours(item: dict) -> bool:
            text = _user_text(item)
            return item.get("id") == out.stable_id or (text is not None and _normalized(text) == _normalized(out.text))

        start = max((n for n, item in enumerate(items) if ours(item)), default=-1)
        rest = items[start + 1 :]
        texts = [text for item in rest if (text := last_assistant_text([item])) is not None]
        return texts, any(_user_text(item) is not None for item in rest)

    async def _Interrupt(self, effect: Interrupt) -> bool:
        """Interrupt, then whether the snapshot shows the session stopped (a deleted session runs nothing)."""
        try:
            await self.client.interrupt(effect.session_id)
        except OmnigentAPIError as error:
            if error.status == 404:
                return True
            raise
        return await self.client.interrupt_settled(effect.session_id)

    async def _Merge(self, effect: Merge):
        """The MergeResult; once merged, the vault (with the verdict) is committed as `card_merged`."""
        project, number, card = effect.key
        git = self.registry.gits[project]

        def merge():
            result = git.merge_card(number, card)
            if result.merged:
                git.commit_vault(effect.vault, "card_merged", card)
            return result

        return await asyncio.to_thread(merge)

    async def _Publish(self, effect: Publish) -> Published | bool | None:
        """Published when the latest revision has no PR record yet; else True once the later commits were pushed, None
        when there were none."""
        project, number, _ = effect.key
        git = self.registry.gits[project]

        def publish():
            revision = effect.vault.revision
            pr = pull_request_view(self.registry.pr_states.history(effect.vault), revision)
            if pr["current"]:
                if git.plan_unpushed(number):
                    git.push_plan(number)
                    return True
                return None
            previous = None
            if pr["url"] is not None:  # a revision r >= 2: the previous record's PR, if GitHub still shows it open
                previous = git.pull_request_state(number, pr["url"])
                if previous == "open":
                    git.push_plan(number)
                    return Published(revision, pr["url"], opened=False)
            return Published(revision, git.publish_plan(number, effect.title, effect.body), opened=True, previous=previous)

        return await asyncio.to_thread(publish)

    async def _MergePullRequest(self, effect: MergePullRequest):
        """The PullRequestMerge, or None when the Plan branch has unpushed commits (refused); a merged Plan loses its card
        worktrees and branches."""
        project, number = effect.plan
        git = self.registry.gits[project]

        def merge():
            if git.plan_unpushed(number):
                return None
            result = git.merge_pull_request(number, effect.url)
            if result.state == "merged":
                git.remove_card_worktrees(number)
            return result

        return await asyncio.to_thread(merge)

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
        self.archived.add(effect.session_id)
        try:
            await self.client.archive_session(effect.session_id)
        except OmnigentAPIError as error:
            if error.status != 404:
                raise

    async def _RejectPlan(self, effect: RejectPlan) -> list[str]:
        project, number = effect.plan
        sessions = list(effect.sessions)
        self.archived.update(sessions)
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

