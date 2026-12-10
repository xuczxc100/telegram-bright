"""Feature and memory tests for telegram-bright (ex skill + chat state).

Covers:
- ex profile gating (default off; TG_PROFILE switches it on)
- chat state persistence across State reloads
- /new session reset semantics (session rotates, model override)
- ex_learning write rules used by character memory (memories.md / persona.md)
- end-to-end: a saved memory appears in the memories prompt and a forgotten one does not
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/opt/cursor-ex/lib")
sys.path.insert(0, "/opt/telegram-bright")

from bot import State  # noqa: E402

PROFILE_VARS = ("TG_PROFILE", "EX_IMMERSIVE")


def _clean_env():
    return {k: v for k, v in os.environ.items() if k not in PROFILE_VARS}


class ExProfileGatingTests(unittest.TestCase):
    def test_default_is_off_without_tg_profile(self):
        from ex_router import immersive, is_ex_profile

        with patch.dict(os.environ, _clean_env(), clear=True):
            self.assertFalse(is_ex_profile())
            self.assertFalse(immersive())

    def test_tg_profile_truthy_values_enable_ex(self):
        from ex_router import is_ex_profile

        for value in ["ex", "EX", " yes ", "1", "true"]:
            with patch.dict(os.environ, {"TG_PROFILE": value}, clear=True):
                self.assertTrue(is_ex_profile(), value)

    def test_other_profile_values_stay_off(self):
        from ex_router import is_ex_profile

        for value in ["", "normal", "0", "no"]:
            with patch.dict(os.environ, {"TG_PROFILE": value}, clear=True):
                self.assertFalse(is_ex_profile(), value)

    def test_immersive_can_be_disabled_under_ex_profile(self):
        from ex_router import immersive

        with patch.dict(os.environ, {"TG_PROFILE": "ex", "EX_IMMERSIVE": "off"}, clear=True):
            self.assertFalse(immersive())
        with patch.dict(os.environ, {"TG_PROFILE": "ex"}, clear=True):
            self.assertTrue(immersive())


class ChatStatePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_offset_and_chat_survive_reload(self):
        st = State(self.path)
        st.offset = 42
        st.set_bridge_model("user-1", "claude-haiku-5-5")
        reloaded = State(self.path)
        self.assertEqual(reloaded.offset, 42)
        self.assertEqual(reloaded.chat("user-1").get("bridge_model"), "claude-haiku-5-5")

    def test_model_override_can_be_cleared(self):
        st = State(self.path)
        st.set_bridge_model("user-1", "claude-haiku-5-5")
        st.set_bridge_model("user-1", None)
        self.assertFalse(State(self.path).chat("user-1").get("bridge_model"))

    def test_state_file_is_plain_json(self):
        st = State(self.path)
        st.set_bridge_model("user-1", "claude-haiku-5-5")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIn("chats", data)


class NewSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = State(Path(self.tmp.name) / "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_session_rotates_bridge_chat_id(self):
        before = self.st.chat("user-1")["bridge_chat_id"]
        after = self.st.reset_chat("user-1")
        self.assertNotEqual(before, after)
        self.assertEqual(self.st.chat("user-1")["bridge_chat_id"], after)

    def test_new_session_keeps_telegram_routing(self):
        self.st.chat("user-1")
        self.st._transact(lambda: self.st.data["chats"]["user-1"].update(
            last_tg_chat_id=12345, last_thread_id=7))
        self.st.reset_chat("user-1")
        rec = self.st.chat("user-1")
        self.assertEqual(rec["last_tg_chat_id"], 12345)
        self.assertEqual(rec["last_thread_id"], 7)

    def test_new_session_clears_pending_and_queue(self):
        self.st.chat("user-1")
        self.st._transact(lambda: self.st.data["chats"]["user-1"].update(
            pending=[{"x": 1}], inject_queue=[{"y": 2}]))
        self.st.reset_chat("user-1")
        rec = self.st.chat("user-1")
        self.assertEqual(rec["pending"], [])
        self.assertEqual(rec["inject_queue"], [])

    def test_new_session_keeps_model_override(self):
        """/model's reply promises /new does not clear the model setting."""
        self.st.set_bridge_model("user-1", "claude-haiku-5-5")
        self.st.reset_chat("user-1")
        self.assertEqual(self.st.chat("user-1").get("bridge_model"), "claude-haiku-5-5")


class ExLearningMemoryTests(unittest.TestCase):
    """Character memory write rules (ex_learning.apply) and prompt effects."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_root = os.environ.get("EX_EXES_ROOT")
        self.root = Path(self.tmp.name) / "exes"
        self.root.mkdir()
        os.environ["EX_EXES_ROOT"] = str(self.root)
        char = self.root / "tester"
        char.mkdir()
        for name in ("SKILL.md", "memories.md", "persona.md"):
            (char / name).write_text(f"# {name}\n", encoding="utf-8")
        import ex_paths, ex_learning, ex_router
        for mod in (ex_paths, ex_learning, ex_router):
            importlib.reload(mod)
        self.learn = ex_learning
        self.router = ex_router

    def tearDown(self):
        if self.prev_root is None:
            os.environ.pop("EX_EXES_ROOT", None)
        else:
            os.environ["EX_EXES_ROOT"] = self.prev_root
        self.tmp.cleanup()

    def _memory(self, **over):
        payload = {"kind": "memory", "op": "upsert", "key": "pet.name",
                   "text": "小橘", "reason": "使用者說明", "evidence": "使用者說：我的貓叫小橘",
                   "source": "user"}
        payload.update(over)
        return payload

    def test_memory_must_come_from_user(self):
        with self.assertRaises(ValueError):
            self.learn.apply("tester", self._memory(source="self"))

    def test_thought_must_come_from_self(self):
        with self.assertRaises(ValueError):
            self.learn.apply("tester", {"kind": "thought", "key": "tone.warm", "text": "溫和",
                                        "reason": "觀察", "source": "user"})

    def test_memory_requires_evidence(self):
        with self.assertRaises(ValueError):
            self.learn.apply("tester", self._memory(evidence=""))

    def test_unknown_field_rejected(self):
        with self.assertRaises(ValueError):
            self.learn.apply("tester", self._memory(extra="x"))

    def test_invalid_key_rejected(self):
        with self.assertRaises(ValueError):
            self.learn.apply("tester", self._memory(key="Bad Key"))

    def test_upsert_then_forget_then_restore_requires_explicit_flag(self):
        self.assertTrue(self.learn.apply("tester", self._memory())["changed"])
        self.assertTrue(self.learn.apply("tester", {"kind": "memory", "op": "forget",
                                                    "key": "pet.name", "reason": "使用者要求忘記"})["changed"])
        with self.assertRaises(ValueError):
            self.learn.apply("tester", self._memory())
        self.assertTrue(self.learn.apply("tester", self._memory(restore=True))["changed"])

    def test_identical_upsert_is_noop(self):
        self.learn.apply("tester", self._memory())
        second = self.learn.apply("tester", self._memory())
        self.assertFalse(second["changed"])

    def test_entry_limit_for_memory(self):
        for i in range(64):
            self.learn.apply("tester", self._memory(key=f"fact.k{i}", text=f"v{i}"))
        with self.assertRaises(ValueError):
            self.learn.apply("tester", self._memory(key="fact.overflow", text="x"))

    def test_symlinked_memory_file_refused(self):
        target = Path(self.tmp.name) / "outside.md"
        target.write_text("x", encoding="utf-8")
        mem = self.root / "tester" / "memories.md"
        mem.unlink()
        mem.symlink_to(target)
        with self.assertRaises(ValueError):
            self.learn.apply("tester", self._memory())

    def test_saved_memory_reaches_memories_prompt_and_forget_removes_it(self):
        self.learn.apply("tester", self._memory())
        prompt = self.router.build_persona_prompt("tester", mode="memories")
        self.assertIn("小橘", prompt)
        self.learn.apply("tester", {"kind": "memory", "op": "forget",
                                    "key": "pet.name", "reason": "使用者要求忘記"})
        prompt = self.router.build_persona_prompt("tester", mode="memories")
        self.assertNotIn("小橘", prompt)


if __name__ == "__main__":
    unittest.main()
