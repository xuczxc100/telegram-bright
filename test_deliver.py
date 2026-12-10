import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import deliver
from deliver import (
    acquire_lock,
    already_tg_delivered,
    attach_repair,
    follow_job,
    inspect_telegram,
    live_stream_enabled,
    mark_tg_delivered,
    parse_args,
    repair_telegram,
    spawn_worker,
    telegram_needs_repair,
)


class LiveStreamFlagTests(unittest.TestCase):
    def test_default_on(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TG_LIVE_STREAM", None)
            self.assertTrue(live_stream_enabled())

    def test_off_when_set(self):
        with patch.dict(os.environ, {"TG_LIVE_STREAM": "0"}):
            self.assertFalse(live_stream_enabled())


class InspectTests(unittest.TestCase):
    def test_parses_systemctl_show(self):
        def run(cmd, **kw):
            return subprocess.CompletedProcess(
                cmd, 0, "ActiveState=failed\nSubState=dead\nMainPID=0\nResult=exit-code\n", ""
            )

        info = inspect_telegram(run)
        self.assertEqual(info["ActiveState"], "failed")
        self.assertEqual(info["MainPID"], 0)
        self.assertFalse(info["alive"])
        self.assertTrue(telegram_needs_repair(info))

    def test_active_with_dead_pid_needs_repair(self):
        info = {"ActiveState": "active", "alive": False, "MainPID": 1}
        self.assertTrue(telegram_needs_repair(info))

    def test_healthy_does_not_need_repair(self):
        self.assertFalse(telegram_needs_repair({"ActiveState": "active", "alive": True}))


class RepairTests(unittest.TestCase):
    def test_healthy_skips_restart(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        out = repair_telegram(
            run=run,
            inspect=lambda: {"ActiveState": "active", "alive": True, "MainPID": 1},
        )
        self.assertTrue(out["ok"])
        self.assertFalse(out["repaired"])
        self.assertIn("正常", out["note"])
        self.assertEqual(calls, [])

    def test_failed_unit_is_restarted(self):
        states = [
            {"ActiveState": "failed", "alive": False, "MainPID": 0},
            {"ActiveState": "active", "alive": True, "MainPID": 9},
        ]

        def inspect():
            return states.pop(0) if len(states) > 1 else states[0]

        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        out = repair_telegram(run=run, sleep=lambda _: None, inspect=inspect)
        self.assertTrue(out["ok"])
        self.assertTrue(out["repaired"])
        self.assertIn("已重啟", out["note"])
        self.assertTrue(any(cmd[:2] == ["systemctl", "restart"] for cmd in calls))


class AttachTests(unittest.TestCase):
    def test_keeps_result_and_appends_repair(self):
        self.assertEqual(attach_repair("結果", None), "結果")
        text = attach_repair("結果", {"note": "Telegram worker 當時已掛，已重啟"})
        self.assertTrue(text.startswith("結果"))
        self.assertIn("已重啟", text)

    def test_empty_result_placeholder(self):
        text = attach_repair("", {"note": "Telegram worker 正常"})
        self.assertIn("Telegram worker 正常", text)
        self.assertIn("文字", text)


class SpawnTests(unittest.TestCase):
    def test_uses_independent_systemd_scope(self):
        seen = []

        def runner(args, **kw):
            seen.append(args)
            return None

        job = "ab" * 16
        unit = spawn_worker(job, 42, 9, "42", runner=runner)
        self.assertEqual(unit, f"cursor-tg-deliver-{job}.scope")
        args = seen[0]
        self.assertEqual(args[0], "systemd-run")
        self.assertIn("--scope", args)
        self.assertIn(f"--unit={unit}", args)
        self.assertNotIn("StandardOutput=journal", args)
        self.assertNotIn("StandardError=journal", args)
        self.assertIn("--job-id", args)
        self.assertIn(job, args)
        self.assertIn("--user-key", args)
        self.assertIn("--thread-id", args)

    def test_falls_back_when_systemd_run_rejected(self):
        seen = []

        class FakeProc:
            def __init__(self, args, **kw):
                seen.append(args)
                self.rc = 1 if args and args[0] == "systemd-run" else None

            def poll(self):
                return self.rc

        job = "ef" * 16
        spawn_worker(job, 42, 9, "42", runner=FakeProc)
        self.assertEqual(seen[0][0], "systemd-run")
        self.assertEqual(seen[1][0], __import__("sys").executable)
        self.assertIn("--job-id", seen[1])


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patcher = patch.object(deliver, "JOBS_DIR", Path(self.tmp.name))
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_lock_is_exclusive_and_mark_persists(self):
        job = "cd" * 16
        fd = acquire_lock(job)
        self.assertIsNotNone(fd)
        self.assertIsNone(acquire_lock(job))
        os.close(fd)
        self.assertFalse(already_tg_delivered(job))
        mark_tg_delivered(job)
        self.assertTrue(already_tg_delivered(job))


class FollowTests(unittest.IsolatedAsyncioTestCase):
    async def test_yields_live_content_then_result(self):
        class Mod:
            class Job:
                def __init__(self, job_id):
                    self.id = job_id

            class Renderer:
                def __init__(self):
                    self.content = "完成結果"
                    self.result_text = "完成結果"

                def feed(self, ev):
                    if ev.get("kind") == "text":
                        return [("content", "先看 bot。")]
                    return []

            @staticmethod
            async def tail_job(job):
                yield {"kind": "text"}

            @staticmethod
            def job_failure_note(job, renderer):
                return ""

            @staticmethod
            def render_finished_job(job):
                return "完成結果"

        with patch.object(deliver, "_bridge", return_value=Mod):
            events = [ev async for ev in follow_job("aa" * 16)]
        self.assertEqual(events[0]["content"], "完成結果")
        self.assertTrue(events[-1]["done"])
        self.assertEqual(events[-1]["content"], "完成結果")


class BridgeImportTests(unittest.TestCase):
    def test_telegram_python_imports_jobio(self):
        import sys

        root = "/opt/claude-code-telegram-bridge"
        if root not in sys.path:
            sys.path.insert(0, root)
        import bridge

        self.assertTrue(hasattr(bridge, "Job"))
        self.assertTrue(hasattr(bridge, "Renderer"))
        self.assertTrue(callable(bridge.tail_job))


class LivePublisherTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_each_sentence_once(self):
        calls = []

        class FakeTg:
            async def call(self, method, **params):
                calls.append((method, params))
                return {"message_id": 10 + len(calls)}

        with patch.object(deliver, "STATE_FILE", Path(tempfile.gettempdir()) / "no-such-state.json"):
            pub = deliver.LivePublisher(FakeTg(), chat_id=1, status_id=9, user_key="1", job_id="ab" * 16)
            await pub.push("第一句。第二句還沒")
            await pub.push("第一句。第二句還沒完。第三")
            await pub.push("第一句。第二句還沒完。第三句也到了。", final=True)

        methods = [c[0] for c in calls]
        texts = [c[1]["text"] for c in calls]
        self.assertEqual(methods[0], "editMessageText")
        self.assertEqual(texts, ["第一句。", "第二句還沒完。", "第三句也到了。"])
        self.assertEqual(methods[1:], ["sendMessage", "sendMessage"])


class ParseTests(unittest.TestCase):
    def test_required_args(self):
        args = parse_args(["--job-id", "aa", "--tg-chat", "1", "--user-key", "42"])
        self.assertEqual(args.job_id, "aa")
        self.assertEqual(args.tg_chat, 1)
        self.assertEqual(args.user_key, "42")


if __name__ == "__main__":
    unittest.main()
