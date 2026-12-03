import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aliyun.log.queriedlog import QueriedLog
from claude_agent_sdk import ResultMessage, create_sdk_mcp_server
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

from business_ops_qa.agent import Answer, ClaudeInvestigator
from business_ops_qa.config import AccessPolicy, Grant, Identity, LogSource, Settings, Source
from business_ops_qa.feishu import FeishuBot
from business_ops_qa.privacy import Redactor
from business_ops_qa.sources import OrderData, QueryResult, TraceLogs
from business_ops_qa.state import ConversationStore, Message
from business_ops_qa.worker import Worker

ALICE = Identity("tenant", "cli_app", "ou_alice")
BOB = Identity("tenant", "cli_app", "ou_bob")
GRANT = Grant(frozenset({"payments"}), frozenset({"unit-a"}))
REVISION = "a" * 40
LOG_SOURCE = LogSource("https://cn-hangzhou.log.aliyuncs.com", "p", "l", "trace_id", "scope_key")


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.db"
        self.now = 1000
        self.store = ConversationStore(self.path, clock=lambda: self.now)

    async def test_queue_order_and_lease_recovery(self):
        first = Message(ALICE, "om_1", "订单 O1")
        self.assertTrue(self.store.enqueue(first))
        self.assertFalse(self.store.enqueue(first))
        self.store.enqueue(Message(ALICE, "om_2", "这笔呢"))
        self.store.enqueue(Message(BOB, "om_3", "另一笔"))
        stale_turn = self.store.claim(10)
        self.assertEqual(self.store.claim(10).message.message_id, "om_3")
        self.assertIsNone(self.store.claim(10))

        self.now += 11
        restarted = ConversationStore(self.path, clock=lambda: self.now)
        recovered = restarted.claim(10)
        self.assertEqual(recovered.message, first)
        self.assertFalse(restarted.save_answer(stale_turn, "过期结果", [], GRANT.key))
        self.assertTrue(restarted.save_answer(recovered, "已到账", [], GRANT.key))
        delivery = restarted.claim(10)
        self.assertEqual(delivery.answer, "已到账")
        self.assertTrue(restarted.finish(delivery, "sent", "om_reply"))
        follow_up = restarted.claim(10)
        self.assertEqual(follow_up.message.message_id, "om_2")
        self.assertEqual(restarted.history(follow_up, GRANT.key), [{"question": "订单 O1", "answer": "已到账"}])
        self.assertEqual(restarted.history(follow_up, "changed-access"), [])

    async def test_reply_retry_reuses_answer_and_rechecks_access(self):
        policy = Mock()
        policy.get.return_value = GRANT
        bot = Mock()
        bot.reply = AsyncMock(side_effect=[OSError, "om_reply"])
        investigator = Mock()
        investigator.answer = AsyncMock(return_value=Answer("订单状态正常", []))
        worker = Worker(self.store, policy, investigator, bot)
        self.store.enqueue(Message(ALICE, "om_1", "查订单"))
        await worker.process_next()
        await worker.process_next()
        self.assertFalse(await worker.process_next())
        self.now += 6
        await worker.process_next()
        self.assertEqual(investigator.answer.await_count, 1)
        self.assertEqual(bot.reply.await_args_list[0], bot.reply.await_args_list[1])

        self.store.enqueue(Message(ALICE, "om_2", "再查一次"))
        await worker.process_next()
        policy.get.return_value = None
        await worker.process_next()
        self.assertEqual(bot.reply.await_count, 2)
        self.assertFalse(await worker.process_next())

    async def test_feishu_only_enqueues_authorized_private_text(self):
        policy = Mock()
        policy.get.side_effect = lambda actor: GRANT if actor == ALICE else None
        bot = FeishuBot("cli_app", "fake-secret", policy, self.store, Redactor(["db-secret"]))

        def packet(sender, chat, message_id):
            return P2ImMessageReceiveV1({
                "header": {"app_id": "cli_app", "tenant_key": "tenant"},
                "event": {
                    "sender": {"sender_id": {"open_id": sender}, "sender_type": "user", "tenant_key": "tenant"},
                    "message": {"chat_type": chat, "message_type": "text", "message_id": message_id,
                                "content": json.dumps({"text": "订单 O1 db-secret"})},
                },
            })

        bot.on_message(packet(BOB.user, "p2p", "om_1"))
        bot.on_message(packet(ALICE.user, "group", "om_2"))
        bot.on_message(packet(ALICE.user, "p2p", "om_3"))
        bot.on_message(packet(ALICE.user, "p2p", "om_3"))
        turn = self.store.claim(10)
        self.assertEqual(turn.message, Message(ALICE, "om_3", "订单 O1 [已隐藏]"))
        self.assertIsNone(self.store.claim(10))

    async def test_feishu_replies_to_original_message_with_stable_request_id(self):
        bot = FeishuBot("cli_app", "fake-secret", Mock(), self.store, Redactor([]))
        bot.client = Mock()
        reply = bot.client.im.v1.message.reply
        reply.return_value.success.return_value = True
        reply.return_value.data.message_id = "om_reply"
        self.assertEqual(await bot.reply("om_original", "订单处理中", "stable-id"), "om_reply")
        request = reply.call_args.args[0]
        self.assertEqual(request.paths["message_id"], "om_original")
        self.assertEqual(request.body.uuid, "stable-id")
        self.assertEqual(json.loads(request.body.content), {"text": "订单处理中"})


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_order_lookup_uses_read_only_transaction_and_bound_scope(self):
        source = OrderData("dsn", ("ops", "orders"), ("ops", "callbacks"))
        connection = AsyncMock()
        connection.__aenter__.return_value = connection
        connection.execute.return_value.fetchall.return_value = [{"status": "PENDING", "payload": "RAW_PAYLOAD"}]
        with patch("business_ops_qa.sources.psycopg.AsyncConnection.connect", return_value=connection) as connect:
            result = await source.order("O1", GRANT.scopes)
        self.assertIn("default_transaction_read_only=on", connect.call_args.kwargs["options"])
        statement, params = connection.execute.await_args.args
        self.assertEqual(statement.as_string(), (
            'SELECT status, updated_at, trace_id FROM "ops"."orders" '
            'WHERE order_id = %s AND scope_key = ANY(%s) LIMIT 2'
        ))
        self.assertEqual(params, ("O1", ["unit-a"]))
        self.assertEqual(result, QueryResult("ok", [{"status": "PENDING"}]))

    async def test_sls_post_filters_unauthorized_rows_and_hides_unapproved_fields(self):
        sls = TraceLogs("fake", "fake", None)
        logs = [
            QueriedLog(1700000000, "", {
                "trace_id": "trace-a", "scope_key": "unit-a",
                "error_code": "STATUS_CONFLICT", "message": "raw payload",
            }),
            QueriedLog(1700000001, "", {
                "trace_id": "trace-a", "scope_key": "unit-b", "error_code": "INACCESSIBLE",
            }),
        ]
        with patch("business_ops_qa.sources.LogClient") as client:
            client.return_value.get_logs.return_value = SimpleNamespace(
                get_logs=lambda: logs, is_completed=lambda: True,
            )
            result = await sls.search(LOG_SOURCE, "trace-a", GRANT.scopes, 1699999900, 1700000100)
        self.assertEqual(result.status, "incomplete")
        self.assertEqual(result.rows, [{"error_code": "STATUS_CONFLICT", "time": "2023-11-14T22:13:20+00:00"}])
        request = client.return_value.get_logs.call_args.args[0]
        self.assertEqual(request.get_query(), 'trace_id:"trace-a" and (scope_key:"unit-a")')

    async def test_agent_turn_mounts_scoped_native_tools_and_renders_checked_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            payments = root / "payments"
            payments.mkdir()
            (payments / "callback.py").write_text("STATUS_CONFLICT = 1\n")
            outside = root / "outside.py"
            outside.write_text("not authorized\n")
            settings = Settings(
                "cli_app", root / "state.db", root / "access.toml", root,
                {"payments": Source(payments, REVISION, LOG_SOURCE)},
                ("ops", "orders"), ("ops", "callbacks"), {},
            )
            orders = Mock(order=AsyncMock(return_value=QueryResult("ok", [{"status": "PENDING"}])))
            audit = Mock()
            authorized = Mock(return_value=True)
            handlers = {}

            def register(name, *, tools):
                handlers.update({definition.name: definition.handler for definition in tools})
                return create_sdk_mcp_server(name, tools=tools)

            async def fake_query(*, prompt, options):
                self.assertEqual(json.loads(prompt)["history"][0]["question"], "订单 O1")
                self.assertEqual(options.cwd, root)
                self.assertEqual(options.tools, ["Glob", "Grep", "Read"])
                self.assertEqual(set(options.mcp_servers), {"orders", "sls"})
                self.assertEqual(options.env["OPS_PROD_DB_DSN"], "")
                guard = options.hooks["PreToolUse"][0].hooks[0]
                for target, decision in ((str(outside), "deny"), ("payments/callback.py", "allow")):
                    checked = await guard({"tool_name": "Read", "tool_input": {"file_path": target}}, None, None)
                    self.assertEqual(checked["hookSpecificOutput"]["permissionDecision"], decision)

                lookup = handlers["get_order_status"]
                response = await lookup({"order_id": "O1"})
                data = json.loads(response["content"][0]["text"])
                self.assertEqual(data["rows"], [{"status": "PENDING"}])
                self.assertEqual(data["evidence_id"], "E1")
                authorized.return_value = False
                denied = await lookup({"order_id": "O1"})
                self.assertEqual(json.loads(denied["content"][0]["text"]), {"status": "forbidden"})
                authorized.return_value = True
                hook = options.hooks["PostToolUse"][0].hooks[0]
                recorded = await hook({
                    "tool_input": {"file_path": str(payments / "callback.py")},
                    "tool_response": {"type": "text", "file": {"startLine": 1, "numLines": 1}},
                }, None, None)
                self.assertIn("E2", recorded["hookSpecificOutput"]["additionalContext"])
                yield ResultMessage(
                    subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                    num_turns=1, session_id="fake", structured_output={
                        "kind": "finding", "conclusion": "发现状态冲突", "references": ["E1", "E2", "fake"],
                        "next_step": "核对发布记录",
                    },
                )

            investigator = ClaudeInvestigator(settings, orders, Mock(), Redactor([]))
            history = [{"question": "订单 O1", "answer": "待处理"}]
            with (
                patch.dict(os.environ, {"OPS_PROD_DB_DSN": "private-dsn"}),
                patch("business_ops_qa.agent.query", fake_query),
                patch("business_ops_qa.agent.create_sdk_mcp_server", register),
            ):
                answer = await investigator.answer("为什么？", history, GRANT, authorized, audit)
        orders.order.assert_awaited_once_with("O1", GRANT.scopes)
        self.assertIn("尚未确认线上代码版本", answer.text)
        self.assertIn(f"payments/callback.py:1-1 @ {REVISION}", answer.text)
        self.assertEqual(len(answer.references), 2)

    async def test_access_rules_are_reloaded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            access = root / "access.toml"
            access.write_text(
                '[[users]]\ntenant_key="tenant"\nopen_id="ou_alice"\n'
                'services=["payments"]\nscopes=["unit-a"]\n'
            )
            settings = Settings(
                "cli_app", root / "db", access, root / "code",
                {"payments": Source(root / "code" / "payments", REVISION, None)},
                ("ops", "orders"), ("ops", "callbacks"), {},
            )
            policy = AccessPolicy(settings)
            self.assertEqual(policy.get(ALICE), GRANT)
            access.write_text("users = []\n")
            self.assertIsNone(policy.get(ALICE))
