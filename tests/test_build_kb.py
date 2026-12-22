"""知识库生成器单测：生成确定性、人工区保留、--check 防过期。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import build_kb  # noqa: E402


def make_mini_repo(root: Path) -> None:
    (root / "src" / "open_ai_coworker").mkdir(parents=True)
    (root / "src" / "open_ai_coworker" / "profile.py").write_text(
        '"""档案模块。"""\n\n\nclass CoworkerProfile:\n    def to_dict(self):\n        return {}\n',
        encoding="utf-8",
    )
    (root / "docs").mkdir()
    (root / "docs" / "PRD.md").write_text("# PRD 示例\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_open_ai_coworker.py").write_text(
        "import unittest\n\n\nclass ProfileTest(unittest.TestCase):\n    pass\n",
        encoding="utf-8",
    )


class BuildKbTest(unittest.TestCase):
    def test_generate_and_check_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_mini_repo(root)
            self.assertEqual(build_kb.main(["--root", str(root), "--check"]), 1)
            self.assertEqual(build_kb.main(["--root", str(root)]), 0)
            self.assertEqual(build_kb.main(["--root", str(root), "--check"]), 0)
            page = (root / "docs/kb/identity-onboarding.md").read_text(encoding="utf-8")
            self.assertIn("CoworkerProfile", page)
            self.assertIn("ProfileTest", page)
            context = (root / "docs/kb/context.jsonl").read_text(encoding="utf-8")
            self.assertIn('"requirement": "identity-onboarding"', context)
            self.assertNotIn("devlog", context.splitlines()[0])

    def test_manual_region_preserved_generated_refreshed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_mini_repo(root)
            build_kb.main(["--root", str(root)])
            page_path = root / "docs/kb/identity-onboarding.md"
            page = page_path.read_text(encoding="utf-8")
            page = page.replace(
                "需求出处：PRD 第一期范围第 1 条。", "人工补充：先看这里。"
            )
            page_path.write_text(page, encoding="utf-8")
            # 代码变了：新增函数，生成区应刷新、人工区保留
            profile = root / "src/open_ai_coworker/profile.py"
            profile.write_text(
                profile.read_text(encoding="utf-8")
                + "\n\ndef helper_fn(x):\n    return x\n",
                encoding="utf-8",
            )
            self.assertEqual(build_kb.main(["--root", str(root), "--check"]), 1)
            build_kb.main(["--root", str(root)])
            page = page_path.read_text(encoding="utf-8")
            self.assertIn("人工补充：先看这里。", page)
            self.assertIn("helper_fn(x)", page)
            self.assertEqual(build_kb.main(["--root", str(root), "--check"]), 0)

    def test_generate_is_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_mini_repo(root)
            self.assertEqual(build_kb.generate(root), build_kb.generate(root))


if __name__ == "__main__":
    unittest.main()
