"""脱敏检查脚本单测：构造临时文件验证拦截与放行。

命中样本一律动态拼接，避免样本字面量本身进仓被检查脚本误报。
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_public_safe as checker  # noqa: E402


class ScanTextTest(unittest.TestCase):
    def rules(self, text):
        return [rule for _, rule in checker.scan_text(text)]

    def test_internal_doc_link_blocked(self):
        link = "https://example." + "feishu" + ".cn" + "/file/" + "Abc123"
        self.assertIn("internal-doc-link", self.rules(f"见 {link}"))

    def test_open_platform_api_allowed(self):
        self.assertEqual(self.rules("POST https://open.feishu.cn/open-apis/im/v1/messages"), [])

    def test_private_ip_blocked_public_allowed(self):
        self.assertIn("private-ip", self.rules("host " + "10." + "1.2.3"))
        self.assertIn("private-ip", self.rules("host " + "192." + "168.0.1"))
        self.assertIn("private-ip", self.rules("host " + "172." + "16.0.1"))
        self.assertEqual(self.rules("dns 8.8.8.8"), [])
        self.assertEqual(self.rules("host " + "172." + "32.0.1"), [])

    def test_secret_literal_blocked_env_reference_allowed(self):
        bad = "app_" + "secret" + ' = "' + "a" * 24 + '"'
        self.assertIn("secret-literal", self.rules(bad))
        self.assertEqual(self.rules("从环境变量 FEISHU_APP_SECRET 读取"), [])
        self.assertEqual(self.rules('app_secret = os.environ["FEISHU_APP_SECRET"]'), [])

    def test_secret_literal_with_quoted_key_blocked(self):
        key, value = "app_" + "secret", "a" * 24
        for bad in (
            f'{{"{key}": "{value}"}}',
            f"{{'{key}': '{value}'}}",
            f'"{key}" : "{value}"',
            f'env["{key}"] = "{value}"',
        ):
            self.assertIn("secret-literal", self.rules(bad), bad)
        self.assertEqual(self.rules(f'{{"{key}": "short"}}'), [])

    def test_token_shape_blocked(self):
        self.assertIn("token-shape", self.rules("ghp_" + "A" * 24))

    def test_other_github_repo_blocked_own_allowed(self):
        other = "https://github" + ".com/someone/private-thing"
        self.assertIn("github-repo-url", self.rules(other))
        own = "https://github" + ".com/zhanglunet/open-ai-coworker"
        self.assertEqual(self.rules(own), [])
        # 已确认公开并明确引用的技能包仓库放行
        for allowed in ("obra/superpowers", "zhanglunet/livepowers", "zhanglunet/req-code-kb"):
            self.assertEqual(self.rules("https://github" + ".com/" + allowed), [])
        # 同名但不同 owner 不放行
        self.assertIn(
            "github-repo-url",
            self.rules("https://github" + ".com/someone/superpowers"),
        )


class ScanDirTest(unittest.TestCase):
    def test_scan_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.md").write_text("正常文档，示例上级王经理\n", encoding="utf-8")
            (root / "bad.md").write_text("内网地址 " + "10." + "0.0.1\n", encoding="utf-8")
            findings = checker.scan(root)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0][0].name, "bad.md")
            self.assertEqual(checker.main([str(root)]), 1)

    def test_clean_dir_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "README.md").write_text("# 示例\n", encoding="utf-8")
            self.assertEqual(checker.main([tmp]), 0)


if __name__ == "__main__":
    unittest.main()
