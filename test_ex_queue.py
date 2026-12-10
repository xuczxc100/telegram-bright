import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import bot
import deliver


class ExQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.json"
        self.state = bot.State(self.path)
        self.bot = bot.Bot.__new__(bot.Bot)
        self.bot.state = self.state
        self.bot._locks = {}
        self.bot.send = AsyncMock()

    def tearDown(self):
        self.tmp.cleanup()

    async def test_busy_ex_queues_every_message_without_sending_notice(self):
        self.state.set_active("42", "a"*32, 42, None)
        with patch("bot.is_ex_profile", return_value=True):
            for message in ["欸", "我剛剛想到", "先說這件事"]:
                self.assertFalse(await self.bot.claim_run("42",42,message))
        self.bot.send.assert_not_awaited()
        queued = self.state.chat("42")["inject_queue"]
        self.assertEqual([q["content"] for q in queued],["欸","我剛剛想到","先說這件事"])

    async def test_normal_bot_keeps_busy_notice(self):
        self.state.set_active("42", "a"*32, 42, None)
        with patch("bot.is_ex_profile", return_value=False):
            self.assertFalse(await self.bot.claim_run("42",42,"next"))
        self.bot.send.assert_awaited_once()

    async def dispatch(self, ex):
        http = SimpleNamespace(aclose=AsyncMock())
        tg = SimpleNamespace(call=AsyncMock(return_value={"message_id":123}),http=http)
        bridge = SimpleNamespace(start_job=AsyncMock(return_value={"job_id":"b"*32}),http=http)
        with patch("bot.is_ex_profile",return_value=ex), patch.dict(os.environ,{
            "TELEGRAM_BOT_TOKEN":"test-only", "BRIDGE_API_KEY":"test-only"
        }), patch("bot.TelegramApi",return_value=tg), patch("bot.BridgeClient",return_value=bridge), patch(
            "bot.make_http_client",return_value=http
        ), patch.object(deliver,"STATE_FILE",self.path), patch.object(deliver,"spawn_worker") as spawn:
            await deliver.dispatch_followup("42",42,"角色上下文\n第二則")
        self.assertEqual(bridge.start_job.call_args.args[1],[{"role":"user","content":"角色上下文\n第二則"}])
        self.assertEqual(self.state.chat("42")["active_job"]["job_id"],"b"*32)
        return tg,spawn

    async def test_ex_followup_starts_without_placeholder(self):
        tg,spawn = await self.dispatch(True)
        tg.call.assert_not_awaited()
        self.assertEqual(spawn.call_args.args[2],0)

    async def test_normal_followup_keeps_placeholder(self):
        tg,spawn = await self.dispatch(False)
        tg.call.assert_awaited_once()
        self.assertEqual(tg.call.call_args.kwargs["text"],"接著處理上一則…")
        self.assertEqual(spawn.call_args.args[2],123)


if __name__ == "__main__":
    unittest.main()
