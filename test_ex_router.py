import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/opt/cursor-ex/lib")
sys.path.insert(0, "/opt/telegram-bright")

class ExPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "exes"
        self.root.mkdir()
        self.previous_exes_root = os.environ.get("EX_EXES_ROOT")
        os.environ["EX_EXES_ROOT"] = str(self.root)
        import importlib
        import ex_paths
        importlib.reload(ex_paths)
        self.ex_paths = ex_paths

    def tearDown(self):
        if self.previous_exes_root is None:
            os.environ.pop("EX_EXES_ROOT", None)
        else:
            os.environ["EX_EXES_ROOT"] = self.previous_exes_root
        self.tmp.cleanup()

    def test_slug_reject(self):
        for bad in ["../x", "a/b", "", "白", "has space"]:
            with self.assertRaises(self.ex_paths.PathSafetyError):
                self.ex_paths.validate_slug(bad)

    def test_symlink_escape(self):
        d = self.root / "evil"
        d.mkdir()
        (d / "SKILL.md").symlink_to("/etc/passwd")
        with self.assertRaises(self.ex_paths.PathSafetyError):
            self.ex_paths.exe_file("evil", "SKILL.md")


class ExRouterTests(unittest.TestCase):
    def test_alias_and_create(self):
        from ex_router import normalize_cmd, handle_ex_command, EX_HANDLED
        self.assertEqual(normalize_cmd("/create-ex"), "/create_ex")
        self.assertIn("/create_ex", EX_HANDLED)
        with patch.dict(os.environ, {"TG_PROFILE": "ex"}):
            r = handle_ex_command("/create_ex", "", bot_id="ex", telegram_user_id=1)
        self.assertEqual(r.kind, "agent")
        self.assertIn("EX_SKILL_ROOT", r.agent_prompt or "")

    def test_unknown_not_in_handled(self):
        from ex_router import EX_HANDLED
        self.assertNotIn("/open", EX_HANDLED)
        self.assertNotIn("/todo", EX_HANDLED)


if __name__ == "__main__":
    unittest.main()
