"""Ex skill lifecycle: character exes/<slug> -> registered ex-<slug> wrapper -> active slug per user.

Uses temp dirs via EX_EXES_ROOT, EX_SKILLS_DIR and EX_ACTIVE_STATE; never touches real ex-workspace.
"""

from __future__ import annotations

import importlib
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "/opt/cursor-ex/lib")
sys.path.insert(0, "/opt/telegram-bright")

ENV_KEYS = ("EX_EXES_ROOT", "EX_SKILLS_DIR", "EX_ACTIVE_STATE")


class ExSkillLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.exes = base / "exes"
        self.skills = base / "skills"
        self.exes.mkdir()
        self.skills.mkdir()
        self._prev = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["EX_EXES_ROOT"] = str(self.exes)
        os.environ["EX_SKILLS_DIR"] = str(self.skills)
        os.environ["EX_ACTIVE_STATE"] = str(base / "active.json")
        import ex_paths, ex_register, ex_state
        for mod in (ex_paths, ex_register, ex_state):
            importlib.reload(mod)
        self.paths, self.reg, self.state = ex_paths, ex_register, ex_state

    def tearDown(self):
        for k, v in self._prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _make_character(self, slug, files=("SKILL.md", "memories.md", "persona.md")):
        d = self.exes / slug
        d.mkdir()
        for name in files:
            (d / name).write_text(f"# {name}\n", encoding="utf-8")
        return d

    # --- register / unregister -------------------------------------------------
    def test_register_creates_wrapper_skill(self):
        self._make_character("demo")
        dest = self.reg.register_exe("demo")
        self.assertEqual(dest, self.skills / "ex-demo")
        body = (dest / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("name: ex-demo", body)
        self.assertIn("/use_ex demo", body)
        self.assertIn("exes/demo/memories.md", body)
        self.assertIn("disable-model-invocation: true", body)

    def test_register_writes_wrapper_with_owner_only_mode(self):
        self._make_character("demo")
        dest = self.reg.register_exe("demo")
        mode = stat.S_IMODE((dest / "SKILL.md").stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_register_requires_all_three_files(self):
        for missing in ("SKILL.md", "memories.md", "persona.md"):
            with self.subTest(missing=missing):
                slug = "c-" + missing.split(".")[0].lower()
                files = tuple(f for f in ("SKILL.md", "memories.md", "persona.md") if f != missing)
                self._make_character(slug, files)
                with self.assertRaises(self.paths.PathSafetyError):
                    self.reg.register_exe(slug)
                self.assertFalse((self.skills / f"ex-{slug}").exists())

    def test_register_unknown_character_fails(self):
        with self.assertRaises(Exception):
            self.reg.register_exe("nobody")

    def test_register_rejects_traversal_slug(self):
        for bad in ["../demo", "a/b", "", "Has Space"]:
            with self.subTest(slug=bad), self.assertRaises(self.paths.PathSafetyError):
                self.reg.register_exe(bad)

    def test_unregister_removes_wrapper_and_is_idempotent(self):
        self._make_character("demo")
        self.reg.register_exe("demo")
        self.reg.unregister_exe("demo")
        self.assertFalse((self.skills / "ex-demo").exists())
        self.reg.unregister_exe("demo")  # second call must not raise

    def test_unregister_keeps_character_source(self):
        src = self._make_character("demo")
        self.reg.register_exe("demo")
        self.reg.unregister_exe("demo")
        self.assertTrue((src / "memories.md").is_file())

    def test_list_registered_only_reports_complete_wrappers(self):
        self._make_character("alpha")
        self._make_character("beta")
        self.reg.register_exe("alpha")
        self.reg.register_exe("beta")
        (self.skills / "ex-broken").mkdir()          # no SKILL.md -> not listed
        (self.skills / "other-skill").mkdir()        # not ex- prefixed -> not listed
        self.assertEqual(self.reg.list_registered(), ["alpha", "beta"])

    def test_list_registered_empty_when_skills_dir_missing(self):
        os.environ["EX_SKILLS_DIR"] = str(self.skills / "absent")
        importlib.reload(self.paths)
        importlib.reload(self.reg)
        self.assertEqual(self.reg.list_registered(), [])

    # --- active slug per user --------------------------------------------------
    def test_active_slug_roundtrip_and_clear(self):
        self.assertIsNone(self.state.get_active_slug("ex", 1))
        self.state.set_active_slug("ex", 1, "demo")
        self.assertEqual(self.state.get_active_slug("ex", 1), "demo")
        self.state.clear_active_slug("ex", 1)
        self.assertIsNone(self.state.get_active_slug("ex", 1))

    def test_active_slug_is_isolated_per_user_and_bot(self):
        self.state.set_active_slug("ex", 1, "alpha")
        self.state.set_active_slug("ex", 2, "beta")
        self.state.set_active_slug("other", 1, "gamma")
        self.assertEqual(self.state.get_active_slug("ex", 1), "alpha")
        self.assertEqual(self.state.get_active_slug("ex", 2), "beta")
        self.assertEqual(self.state.get_active_slug("other", 1), "gamma")

    def test_set_active_slug_rejects_invalid_slug(self):
        with self.assertRaises(self.paths.PathSafetyError):
            self.state.set_active_slug("ex", 1, "../etc")
        self.assertIsNone(self.state.get_active_slug("ex", 1))

    def test_corrupt_state_file_reads_as_empty(self):
        Path(os.environ["EX_ACTIVE_STATE"]).write_text("{not json", encoding="utf-8")
        self.assertIsNone(self.state.get_active_slug("ex", 1))
        self.state.set_active_slug("ex", 1, "demo")  # recovers and writes valid JSON
        self.assertEqual(self.state.get_active_slug("ex", 1), "demo")

    def test_state_file_is_owner_only(self):
        self.state.set_active_slug("ex", 1, "demo")
        mode = stat.S_IMODE(Path(os.environ["EX_ACTIVE_STATE"]).stat().st_mode)
        self.assertEqual(mode, 0o600)


if __name__ == "__main__":
    unittest.main()
