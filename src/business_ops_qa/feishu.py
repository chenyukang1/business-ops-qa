import asyncio
import json
import sqlite3

import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1, ReplyMessageRequest, ReplyMessageRequestBody

from .config import IDENTIFIER, AccessPolicy, Identity
from .privacy import Redactor
from .state import ConversationStore, Message


class FeishuBot:
    """Accept permitted direct messages and reply to their original message IDs."""

    def __init__(
        self,
        app_id: str,
        secret: str,
        policy: AccessPolicy,
        state: ConversationStore,
        redactor: Redactor,
    ):
        self.app_id = app_id
        self.secret = secret
        self.policy = policy
        self.state = state
        self.redactor = redactor
        self.client = lark.Client.builder().app_id(app_id).app_secret(secret).timeout(8).build()

    def listen(self) -> None:
        handler = (
            lark.EventDispatcherHandler.builder("", "", lark.LogLevel.WARN)
            .register_p2_im_message_receive_v1(self.on_message)
            .build()
        )
        lark.ws.Client(self.app_id, self.secret, event_handler=handler, log_level=lark.LogLevel.WARN).start()

    def on_message(self, packet: P2ImMessageReceiveV1) -> None:
        header, event = packet.header, packet.event
        if not header or not event or header.app_id != self.app_id:
            return
        message, sender = event.message, event.sender
        if not message or not sender or not sender.sender_id:
            return
        if message.chat_type != "p2p" or message.message_type != "text" or sender.sender_type != "user":
            return
        tenant, user, message_id = header.tenant_key, sender.sender_id.open_id, message.message_id
        if not all(isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in (tenant, user, message_id)):
            return
        if sender.tenant_key and sender.tenant_key != tenant:
            return
        actor = Identity(tenant, self.app_id, user)
        if self.policy.get(actor) is None or not isinstance(message.content, str):
            return
        try:
            content = json.loads(message.content)
        except ValueError:
            return
        if not isinstance(content, dict) or not isinstance(content.get("text"), str):
            return
        question = self.redactor.clean(content["text"], 2000)
        if question:
            try:
                self.state.enqueue(Message(actor, message_id, question))
            except sqlite3.Error:
                # The SDK sends a failure acknowledgment so Feishu can retry.
                raise RuntimeError("Unable to persist incoming message") from None

    async def reply(self, message_id: str, text: str, request_id: str) -> str:
        body = (
            ReplyMessageRequestBody.builder()
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .uuid(request_id)
            .build()
        )
        request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        response = await asyncio.to_thread(self.client.im.v1.message.reply, request)
        if not response.success() or response.data is None or not response.data.message_id:
            raise RuntimeError(f"Feishu reply failed (code {response.code})")
        return response.data.message_id
