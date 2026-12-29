"""上手指南：岗位示例要能照着指南导入、批准，并在起草时发给模型。模型为本地假服务。"""
import contextlib
import io
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import bundle  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402
from test_governance import TempDirCase  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

GUIDE = ROOT / "docs/GUIDE.md"
EXAMPLES = sorted((ROOT / "docs/examples").glob("*.md"))


class GuideTest(unittest.TestCase):
    def test_every_example_is_linked(self):
        linked = set(re.findall(r"\(examples/([\w-]+\.md)\)", GUIDE.read_text(encoding="utf-8")))
        self.assertEqual(linked, {path.name for path in EXAMPLES})
        self.assertTrue(EXAMPLES)


class ExampleTest(TempDirCase, FakeServerCase):
    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return super().cli(*args)

    def adopt(self, path):
        """照指南「照着示例建一个」走一遍，返回这个 AI 同事的数据。"""
        self.assertEqual(self.cli(
            "init", "--force", "--name", "小同", "--department", "产品部", "--supervisor", "王经理",
            "--department-approver", "李小明", "--groups", "oc_demo", "--model-host", "127.0.0.1",
            "--model-name", "m", "--model-groups", "oc_demo", "--patrol-groups", "oc_demo"), 0)
        self.assertEqual(self.cli("onboard", "submit", "--actor", "admin"), 0)
        self.assertEqual(self.cli("onboard", "approve-supervisor", "--actor", "王经理"), 0)
        self.assertEqual(self.cli("onboard", "approve-department", "--actor", "李小明"), 0)
        self.assertEqual(self.cli("import", "submit", str(path), "--map", "群1=oc_demo"), 0)
        store = Store(str(self.dir))
        batches = store.imports.list()
        self.assertEqual(len(batches), 1)
        self.assertEqual(self.cli("import", "approve", batches[0]["id"], "--by", "王经理"), 0)
        return store

    def test_examples_import_and_reach_the_model(self):
        for path in EXAMPLES:
            with self.subTest(path.name):
                for old in self.dir.iterdir():
                    old.unlink()
                items = bundle.parse(path.read_text(encoding="utf-8"))
                kinds = {kind: [i for i in items if i["type"] == kind] for kind in bundle.NAMES}
                store = self.adopt(path)
                self.assertEqual({e["content"] for e in store.memory.list()},
                                 {i["content"] for i in kinds["memory"]})
                self.assertEqual({t["name"] for t in store.schedules.list()}, {i["name"] for i in kinds["schedule"]})
                self.assertFalse(any(t["enabled"] for t in store.schedules.list()))

                url, calls = self.serve(reply())
                with mock.patch.dict("os.environ", {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "k"}):
                    self.assertEqual(self.cli("model", "try", "--group", "oc_demo", "--content", "现在怎么样了？"), 0)
                sent = json.loads(calls[0][2])["messages"][0]["content"]
                for item in [*kinds["requirements"], *kinds["memory"]]:
                    self.assertIn(item["content"].splitlines()[-1], sent)
                for item in kinds["practice"]:
                    self.assertIn(item["name"], sent)
                    self.assertIn(item["steps"].splitlines()[-1], sent)


if __name__ == "__main__":
    unittest.main()
