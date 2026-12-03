import asyncio
import logging
from uuid import NAMESPACE_URL, uuid5

from .agent import ClaudeInvestigator
from .config import AccessPolicy
from .feishu import FeishuBot
from .state import ConversationStore, Turn

LOG = logging.getLogger(__name__)


class Worker:
    """Process one leased turn at a time, keeping computation and delivery retryable."""

    def __init__(
        self,
        store: ConversationStore,
        policy: AccessPolicy,
        investigator: ClaudeInvestigator,
        bot: FeishuBot,
    ):
        self.store = store
        self.policy = policy
        self.investigator = investigator
        self.bot = bot

    async def run(self) -> None:
        while True:
            if not await self.process_next():
                await asyncio.sleep(0.4)

    async def process_next(self) -> bool:
        turn = self.store.claim(seconds=150)
        if turn is None:
            return False
        actor = turn.message.actor
        grant = self.policy.get(actor)
        if grant is None or (turn.grant_key is not None and turn.grant_key != grant.key):
            self.store.finish(turn, "discarded")
            return True
        if turn.answer is not None:
            await self._deliver(turn)
            return True

        try:
            if turn.attempts > 2:
                raise TimeoutError("Turn exceeded the attempt limit")
            history = self.store.history(turn, grant.key)
            async with asyncio.timeout(90):
                answer = await self.investigator.answer(
                    turn.message.question, history, grant,
                    lambda: self.policy.get(actor) == grant,
                    lambda *entry: self.store.audit(turn, *entry),
                )
        except Exception as error:
            LOG.warning("Agent run failed for turn %d (%s)", turn.id, type(error).__name__)
            if turn.attempts < 2:
                self.store.retry(turn, delay=3)
            else:
                self.store.save_answer(
                    turn, "结论：暂时无法完成排查。\n\n下一步：请稍后重试。", [], grant.key,
                )
            return True
        self.store.save_answer(turn, answer.text, answer.references, grant.key)
        return True

    async def _deliver(self, turn: Turn) -> None:
        # Feishu deduplicates a reply UUID for one hour.
        if (
            turn.answer_at is None
            or self.store.clock() >= turn.answer_at + 50 * 60
            or turn.send_attempts > 3
        ):
            self.store.finish(turn, "failed")
            LOG.warning("Reply expired or exhausted retries for turn %d", turn.id)
            return
        actor = turn.message.actor
        request_id = str(uuid5(NAMESPACE_URL, f"feishu:{actor.tenant}:{actor.app}:{turn.message.message_id}"))
        try:
            async with asyncio.timeout(20):
                receipt = await self.bot.reply(turn.message.message_id, turn.answer, request_id)
        except Exception as error:
            LOG.warning("Reply failed for turn %d (%s)", turn.id, type(error).__name__)
            if turn.send_attempts < 3:
                self.store.retry(turn, delay=5 * turn.send_attempts)
            else:
                self.store.finish(turn, "failed")
        else:
            self.store.finish(turn, "sent", receipt)
