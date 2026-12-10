import asyncio
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from bot import Bot, State
from ex_proactive import due, record_inbound, tick


def stamp(day=23, hour=15):
    return datetime(2026, 11, day, hour, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()


class OutreachTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State(Path(self.tmp.name)/"state.json")
        self.now = stamp()
        record_inbound(self.state, "123", 123, "你好", now=self.now-18000, delay=14400)
        self.env = patch.dict(os.environ, {"EX_PROACTIVE": "1"})
        self.env.start()
        self.bot = SimpleNamespace(state=self.state, allowed={"123"},
                                   user_lock=lambda user: asyncio.Lock(),
                                   run_prompt=AsyncMock())

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_daytime_and_idle(self):
        self.assertTrue(due(self.state.chat("123"), self.now))
        self.assertFalse(due(self.state.chat("123"), stamp(hour=9)))
        self.assertFalse(due(self.state.chat("123"), stamp(hour=21)))
        self.assertFalse(due(self.state.chat("123"), self.now-7200))

    def test_no_unsolicited_bootstrap(self):
        self.assertFalse(due({}, self.now))

    def test_busy_pending_and_buffers(self):
        for key in ("active_job", "inject_queue", "pending", "attachment_buffer"):
            rec = self.state.chat("123")
            rec[key] = ["busy"]
            self.assertFalse(due(rec, self.now), key)

    def test_pause_persists_across_messages_and_restart(self):
        self.assertIs(record_inbound(self.state,"123",123,"暫停主動訊息",now=self.now), False)
        record_inbound(self.state,"123",123,"嗨",now=self.now,delay=0)
        reloaded = State(self.state.path)
        self.assertFalse(due(reloaded.chat("123"), self.now))
        self.assertIs(record_inbound(reloaded,"123",123,"恢復主動訊息",now=self.now,delay=0), True)
        self.assertTrue(due(reloaded.chat("123"), self.now))

    async def test_dispatch_and_no_repeated_outreach_without_reply(self):
        with patch("ex_router.resolve_active_slug", return_value="test-persona"), patch(
            "ex_router.build_persona_prompt", return_value="persona-context"
        ) as build:
            await tick(self.bot, now=self.now)
            self.bot.run_prompt.assert_awaited_once()
            build.assert_called_once_with("test-persona")
            self.assertTrue(self.bot.run_prompt.call_args.kwargs["claimed"])
            self.state.clear_active("123")
            await tick(self.bot, now=stamp(day=24))
            self.bot.run_prompt.assert_awaited_once()

    async def test_reply_rearms_but_daily_limit_survives(self):
        with patch("ex_router.resolve_active_slug", return_value="test-persona"), patch(
            "ex_router.build_persona_prompt", return_value="persona-context"
        ):
            await tick(self.bot, now=self.now)
            self.state.clear_active("123")
            record_inbound(self.state,"123",123,"嗨",now=self.now,delay=0)
            await tick(self.bot, now=self.now)
            self.bot.run_prompt.assert_awaited_once()
            await tick(self.bot, now=stamp(day=24))
            self.assertEqual(self.bot.run_prompt.await_count,2)

    async def test_disabled_or_unauthorized_never_dispatches(self):
        with patch.dict(os.environ, {"EX_PROACTIVE":"0"}):
            await tick(self.bot,now=self.now)
        self.bot.allowed={"999"}
        await tick(self.bot,now=self.now)
        self.bot.run_prompt.assert_not_awaited()

    async def test_missing_persona_skips_without_reserving(self):
        with patch("ex_router.resolve_active_slug",return_value=None):
            await tick(self.bot,now=self.now)
        self.assertFalse(self.state.chat("123")["ex_proactive"]["awaiting_reply"])
        self.bot.run_prompt.assert_not_awaited()

    async def test_dispatch_failure_clears_busy_and_does_not_retry(self):
        self.bot.run_prompt.side_effect=RuntimeError("simulated timeout")
        with patch("ex_router.resolve_active_slug",return_value="test-persona"), patch(
            "ex_router.build_persona_prompt",return_value="persona-context"
        ), self.assertLogs("ex_proactive",level="ERROR"):
            await tick(self.bot,now=self.now)
            await tick(self.bot,now=self.now)
        self.assertIsNone(self.state.chat("123")["active_job"])
        self.bot.run_prompt.assert_awaited_once()

    async def test_bot_pause_control_is_handled_before_model(self):
        bot = Bot.__new__(Bot)
        bot.state = self.state
        bot.allowed = {"123"}
        bot.send = AsyncMock()
        bot.run_prompt = AsyncMock()
        update = {"message":{"message_id":1,"chat":{"id":123,"type":"private"},
                             "from":{"id":123},"text":"暫停主動訊息"}}
        with patch.dict(os.environ,{"TG_PROFILE":"ex"}), patch.object(self.state,"write_last_update"):
            await bot.handle_update(update)
        self.assertTrue(self.state.chat("123")["ex_proactive"]["paused"])
        bot.send.assert_awaited_once()
        bot.run_prompt.assert_not_awaited()

    async def test_group_and_unauthorized_input_cannot_arm_outreach(self):
        bot = Bot.__new__(Bot)
        bot.state = self.state
        bot.allowed = {"123"}
        bot.send = AsyncMock()
        with patch.dict(os.environ,{"TG_PROFILE":"ex"}), patch.object(self.state,"write_last_update"):
            for kind in ("group","private"):
                await bot.handle_update({"message":{"message_id":1,"chat":{"id":999,"type":kind},
                                                   "from":{"id":999},"text":"你好"}})
        self.assertNotIn("999",self.state.data["chats"])


if __name__ == "__main__":
    unittest.main()
