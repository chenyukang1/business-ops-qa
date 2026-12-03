import asyncio
import json
import os
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import AsyncMock, Mock, patch

from business_ops_qa.agent import ClaudeInvestigator
from business_ops_qa.config import Grant, LogSource, Settings, Source
from business_ops_qa.privacy import Redactor
from business_ops_qa.sources import QueryResult


class ClaudeSDKTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_code_and_mcp_tools_finish_with_structured_output(self):
        revision = "a" * 40
        now = int(time.time())
        script = [
            ("Read", {"file_path": "outside.py"}),
            ("Read", {"file_path": "payments/callback.py"}),
            ("mcp__orders__get_order_status", {"order_id": "O1"}),
            ("mcp__sls__search_trace", {
                "service": "payments", "trace_id": "trace-a", "start": now - 600, "end": now,
            }),
            ("StructuredOutput", {
                "kind": "finding", "conclusion": "订单仍在等待回调",
                "references": ["E1", "E2", "E3"], "next_step": "",
            }),
        ]
        requests = []

        class AnthropicStub(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.startswith("/v1/messages/count_tokens"):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"input_tokens":100}')
                    return
                index = len(requests)
                requests.append(body)
                if index >= len(script):
                    self.send_error(400, "Unexpected model call")
                    return
                self._send_tool(index, body["model"], *script[index])

            def _send_tool(self, index, model, name, arguments):
                events = [
                    ("message_start", {"message": {
                        "id": f"msg_mock_{index}", "type": "message", "role": "assistant",
                        "model": model, "content": [], "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": 100, "output_tokens": 0},
                    }}),
                    ("content_block_start", {"index": 0, "content_block": {
                        "type": "tool_use", "id": f"toolu_mock_{index}", "name": name, "input": {},
                    }}),
                    ("content_block_delta", {"index": 0, "delta": {
                        "type": "input_json_delta", "partial_json": json.dumps(arguments),
                    }}),
                    ("content_block_stop", {"index": 0}),
                    ("message_delta", {
                        "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                        "usage": {"output_tokens": 30},
                    }),
                    ("message_stop", {}),
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for event, payload in events:
                    data = json.dumps({"type": event, **payload})
                    self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode())
                    self.wfile.flush()

        with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1", 0), AnthropicStub) as server:
            root = Path(directory).resolve()
            payments = root / "payments"
            payments.mkdir()
            (payments / "callback.py").write_text("STATUS_CONFLICT = 1\n")
            (root / "outside.py").write_text("UNAUTHORIZED_CONTENT\n")
            sls = LogSource("https://cn-hangzhou.log.aliyuncs.com", "p", "l", "trace_id", "scope_key")
            settings = Settings(
                "app", root / "db", root / "access", root,
                {"payments": Source(payments, revision, sls)}, ("ops", "orders"), ("ops", "callbacks"), {},
            )
            orders = Mock(order=AsyncMock(return_value=QueryResult("ok", [{"status": "PENDING"}])))
            logs = Mock(search=AsyncMock(return_value=QueryResult("ok", [{"release_commit": revision}])))
            investigator = ClaudeInvestigator(settings, orders, logs, Redactor([]))
            grant = Grant(frozenset({"payments"}), frozenset({"unit-a"}))
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.dict(os.environ, {
                    "ANTHROPIC_API_KEY": "test-only-key",
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                    "OPS_CLAUDE_MODEL": "claude-sonnet-4-6",
                }):
                    async with asyncio.timeout(30):
                        answer = await investigator.answer("查订单 O1", [], grant, lambda: True, Mock())
            finally:
                await asyncio.to_thread(server.shutdown)
                thread.join()

        orders.order.assert_awaited_once_with("O1", grant.scopes)
        logs.search.assert_awaited_once_with(sls, "trace-a", grant.scopes, now - 600, now)
        self.assertEqual(len(requests), len(script))
        self.assertNotIn("UNAUTHORIZED_CONTENT", json.dumps(requests))
        self.assertIn("payments/callback.py:1-", answer.text)
        self.assertNotIn("未核实", answer.text)
        self.assertIn("生产只读库", answer.text)
        self.assertIn("SLS payments", answer.text)
