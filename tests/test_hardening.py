"""部署加固单测：文件权限、日志不含正文、异常请求与空闲连接。"""
import contextlib
import http.client
import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_public_safe as checker  # noqa: E402
from test_governance import TempDirCase  # noqa: E402

from open_ai_coworker import cli  # noqa: E402
from open_ai_coworker.audit import AuditLog  # noqa: E402
from open_ai_coworker.feishu import FeishuAdapter, FeishuVerificationError  # noqa: E402
from open_ai_coworker.im import InboundMessage  # noqa: E402
from open_ai_coworker.inbox import Inbox  # noqa: E402
from open_ai_coworker.storage import write_json  # noqa: E402
from open_ai_coworker.usage import UsageLog  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@unittest.skipUnless(os.name == "posix", "权限位只适用于 POSIX")
class PermissionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "data"
        self.addCleanup(os.umask, os.umask(0o022))  # 常见的宽松默认值

    def test_new_files_are_private(self):
        AuditLog(self.dir / "audit.jsonl").append("a", "b", "c")
        Inbox(self.dir / "inbox.jsonl").append(InboundMessage("feishu", "oc_x", "ou_x", "hi"))
        UsageLog(self.dir / "usage.jsonl").start("g", "h", "m")
        write_json(self.dir / "drafts.json", [])
        self.assertEqual(mode(self.dir), 0o700)
        for path in self.dir.iterdir():
            self.assertEqual(mode(path), 0o600, path.name)

    def test_leftover_temp_file_does_not_widen(self):
        self.dir.mkdir()
        (self.dir / "drafts.json.tmp").write_text("x")
        write_json(self.dir / "drafts.json", [])
        self.assertEqual(mode(self.dir / "drafts.json"), 0o600)

    def run_cli(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["--data-dir", str(self.dir), "audit", "tail"]), 0)
        return err.getvalue()

    def test_old_files_tightened_but_directory_only_warned(self):
        self.dir.mkdir()
        for name in ("inbox.jsonl", "unrelated.txt"):
            (self.dir / name).write_text("")
        self.assertIn("chmod 700", self.run_cli())
        self.assertEqual(mode(self.dir / "inbox.jsonl"), 0o600)
        self.assertEqual(mode(self.dir / "unrelated.txt"), 0o644)
        self.assertEqual(mode(self.dir), 0o755)
        self.dir.chmod(0o700)
        self.assertEqual(self.run_cli(), "")

    def test_symlink_target_untouched(self):
        self.dir.mkdir()
        target = self.dir / "elsewhere"
        target.write_text("")
        (self.dir / "aliases.json").symlink_to(target)
        self.run_cli()
        self.assertEqual(mode(target), 0o644)


class MalformedTest(unittest.TestCase):
    def test_header_not_object_rejected(self):
        adapter = FeishuAdapter("cli_fake", "fake", "verify-me")
        for header in (["x"], "x", 1):
            with self.assertRaises(FeishuVerificationError):
                adapter.handle_event({"header": header, "token": "verify-me"})


class WebhookTest(TempDirCase):
    def setUp(self):
        super().setUp()
        with contextlib.redirect_stdout(io.StringIO()):
            self.init()

    def test_output_has_no_message_text(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.running_server() as post:
            self.assertEqual(post("g1", "虚构的群聊正文"), 200)
        self.assertIn("[inbox] g1 om_g1", out.getvalue())
        self.assertNotIn("虚构的群聊正文", out.getvalue())
        self.assertIn("虚构的群聊正文", (self.dir / "inbox.jsonl").read_text(encoding="utf-8"))

    def test_malformed_requests_get_an_answer(self):
        with contextlib.redirect_stdout(io.StringIO()), self.running_server() as post:
            for raw, code in ((b"[" * 200_000, 400), (b'{"header": ["x"]}', 403)):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    post("", raw=raw)
                self.assertEqual(caught.exception.code, code)
                caught.exception.close()

    def test_silent_connection_dropped(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(cli, "WEBHOOK_IDLE_SECONDS", 0.3), self.running_server() as post:
            with self.assertRaises((OSError, http.client.HTTPException)):
                # 声明的长度比实际多，服务会等剩下的数据，到时断开
                post("", raw=b"{}", headers={"Content-Length": "100"})


class LeakGuardTest(unittest.TestCase):
    def rules(self, text):
        return [rule for _, rule in checker.scan_text(text)]

    def test_unquoted_secret(self):
        value = "a1" * 12
        for line in (f"FEISHU_APP_SECRET={value}", f"export COWORKER_MODEL_API_KEY={value}",
                     f"app_secret: {value}", f"FEISHU_ENCRYPT_KEY={value}  # x"):
            self.assertIn("secret-literal", self.rules(line), line)
        for line in ("FEISHU_APP_SECRET=<在后台复制>", "token = self.tenant_access_token()",
                     "TOKEN_ENV = COWORKER_TASK_TOKEN_NAME"):
            self.assertEqual(self.rules(line), [], line)

    def test_feishu_ids(self):
        for text in ("oc_" + "0a" * 16, "ou_" + "1b" * 16, "cli_" + "a1" * 8):
            self.assertIn("feishu-id", self.rules(f'"{text}"'))
        self.assertEqual(self.rules("oc_xxx ou_wang cli_xxxxxxxxxxxx"), [])

    @unittest.skipUnless((ROOT / ".git").exists(), "不在 Git 仓库里")
    def test_state_files_and_env_ignored_by_git(self):
        names = [*cli.STATE_FILES, ".env", ".env.local", "prod.env", "server.key"]
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", *(f"other/{name}" for name in names)],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.stdout.split(), [f"other/{name}" for name in names])
        kept = subprocess.run(
            ["git", "check-ignore", "--no-index", "ontology/aliases.json",
             "tests/fixtures/ontology_memory/memory.json"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(kept.stdout, "")

    def test_git_repo_skips_ignored_but_not_force_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = ["git", "-C", tmp]
            subprocess.run([*git, "init", "-q"], check=True)
            (root / ".gitignore").write_text(".env\n")
            (root / ".env").write_text("APP_" + "SECRET=" + "a1" * 12 + "\n")
            self.assertEqual(checker.scan(root), [])
            subprocess.run([*git, "add", "-f", ".env"], check=True)
            self.assertEqual([p.name for p, _, _ in checker.scan(root)], [".env"])

    def test_hook_checks_staged_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = ["git", "-C", tmp]
            subprocess.run([*git, "init", "-q"], check=True)
            note = root / "说明.md"
            note.write_text("APP_" + "SECRET=" + "a1" * 12 + "\n", encoding="utf-8")
            subprocess.run([*git, "add", "."], check=True)
            note.write_text("已删掉\n", encoding="utf-8")  # 只改了磁盘，没有重新暂存
            self.assertEqual(checker.scan(root), [])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(checker.main(["--staged", tmp]), 1)
                subprocess.run([*git, "add", "."], check=True)
                self.assertEqual(checker.main(["--staged", tmp]), 0)


if __name__ == "__main__":
    unittest.main()
