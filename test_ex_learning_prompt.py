import os
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,"/opt/cursor-ex/lib")
from ex_learning import apply, unpack
from ex_router import build_persona_prompt


class PromptLearningTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.env=patch.dict(os.environ,{"EX_EXES_ROOT":str(self.root)})
        self.env.start()
        for slug in ["one","two"]:
            d=self.root/slug
            d.mkdir()
            (d/"SKILL.md").write_text("# Virtual character\n<!-- EX_LEARNING_ENABLED -->")
            (d/"memories.md").write_text("# Memories\n")
            (d/"persona.md").write_text("# Persona\n")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_saved_fact_and_revised_thought_in_fresh_prompt(self):
        apply("one",dict(kind="memory",key="drink",text="偏好水",source="user",reason="使用者告知",evidence="我喜歡水"))
        for text in ["偏好安靜","現在也喜歡討論"]:
            apply("one",dict(kind="thought",key="chat",text=text,source="self",reason="互動經驗改變想法"))
        # New prompt construction rereads canonical data, independent of sessions.
        prompt=build_persona_prompt("one")
        self.assertIn("偏好水",prompt)
        self.assertIn("現在也喜歡討論",prompt)
        self.assertIn("互動經驗改變想法",prompt)
        other=build_persona_prompt("two")
        self.assertNotIn("偏好水",other)
        self.assertNotIn("現在也喜歡討論",other)

    def test_learning_is_opt_in_and_scoped_to_selected_character(self):
        enabled=build_persona_prompt("one")
        self.assertIn("learn_ex.py --slug one",enabled)
        self.assertNotIn("learn_ex.py --slug two",enabled)
        (self.root/"one/SKILL.md").write_text("# Existing character")
        self.assertNotIn("learn_ex.py",build_persona_prompt("one"))

    def test_private_memory_opt_in_does_not_change_other_character(self):
        skill=self.root/"one/SKILL.md"
        skill.write_text(skill.read_text()+"\n<!-- EX_PRIVATE_MEMORY_ENABLED -->")
        prompt=build_persona_prompt("one")
        self.assertIn("允許保存對方明確交代要記住的帳號、密碼",prompt)
        self.assertNotIn("對方要求記密碼時說明無法替他保存",prompt)
        self.assertIn("不得把私人資訊帶入搜尋",prompt)
        self.assertIn("不儲存帳密",build_persona_prompt("two"))
        # A permission marker alone must not enable persistence.
        skill.write_text("<!-- EX_PRIVATE_MEMORY_ENABLED -->")
        self.assertNotIn("learn_ex.py",build_persona_prompt("one"))

    def test_private_memory_persists_updates_and_forgets_without_leaking_status(self):
        secret='example-only: Aa \"$`測試!'
        newer="replacement-example-only"
        skill=self.root/"one/SKILL.md"
        skill.write_text(skill.read_text()+"\n<!-- EX_PRIVATE_MEMORY_ENABLED -->")
        payload=dict(kind="memory",key="account.example",text=secret,source="user",
                     reason="要求保存",evidence="對方明確要求保存私人資訊")
        result=subprocess.run([sys.executable,"/opt/cursor-ex/scripts/learn_ex.py","--slug","one"],
                              input=json.dumps(payload),text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stdout)
        self.assertNotIn(secret,result.stdout+result.stderr)
        self.assertIn(json.dumps(secret,ensure_ascii=False),build_persona_prompt("one"))
        stored=unpack((self.root/"one/memories.md").read_text())[1]
        self.assertEqual(stored["entries"]["account.example"]["text"],secret)
        self.assertNotIn(secret,build_persona_prompt("two"))
        self.assertEqual((self.root/"one/memories.md").stat().st_mode & 0o777,0o600)
        apply("one",dict(payload,text=newer))
        self.assertNotIn(secret,build_persona_prompt("one"))
        self.assertIn(newer,build_persona_prompt("one"))
        apply("one",dict(kind="memory",op="forget",key="account.example",reason="要求忘記"))
        self.assertNotIn(newer,build_persona_prompt("one"))
        self.assertNotIn(newer,(self.root/"one/memories.md").read_text())

    def test_forgotten_fact_not_reintroduced_to_fresh_prompt(self):
        apply("one",dict(kind="memory",key="drink",text="不應再出現的內容",source="user",reason="告知",evidence="明確原話"))
        apply("one",dict(kind="memory",op="forget",key="drink",reason="使用者要求"))
        prompt=build_persona_prompt("one")
        self.assertNotIn("不應再出現的內容",prompt)
        self.assertNotIn("明確原話",prompt)


if __name__=="__main__":
    unittest.main()
