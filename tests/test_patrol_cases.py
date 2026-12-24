"""巡检的虚构群聊用例与试跑脚本。用本地假服务，不评价模型判断得准不准。"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import try_patrol  # noqa: E402
from open_ai_coworker import ModelClient  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

CASES = try_patrol.load_cases()


def answer(case):
    """按用例的标准答案伪造模型输出；承诺一律写成昨天到期。"""
    return reply(json.dumps([
        {"编号": number, "类型": "承诺", "到期日": "2026-01-07"}
        if "给" in case["messages"][number - 1]["text"] or "我把" in case["messages"][number - 1]["text"]
        else {"编号": number, "类型": "问题"}
        for number in case["expect"]
    ], ensure_ascii=False))


class CaseFileTest(unittest.TestCase):
    def test_well_formed(self):
        self.assertEqual(len(CASES), 15)
        self.assertEqual(len({case["id"] for case in CASES}), 15)
        self.assertEqual(sum(not case["expect"] for case in CASES), 8)
        for case in CASES:
            with self.subTest(case=case["id"]):
                self.assertEqual(set(case), {"id", "topic", "expect", "why", "messages"})
                hours = [item["hours_ago"] for item in case["messages"]]
                self.assertEqual(hours, sorted(hours, reverse=True))
                for number, item in enumerate(case["messages"], 1):
                    self.assertLess(item.get("reply_to", 0), number)
                    self.assertTrue(item["text"] or item["type"] != "text")


class ScriptTest(FakeServerCase):
    def run_main(self, url, *args):
        out, err = io.StringIO(), io.StringIO()
        env = {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = try_patrol.main(["--model", "m", *args])
        return code, out.getvalue(), err.getvalue()

    def test_expected_answers_pass_program_checks(self):
        """标准答案本身必须满足程序的核对规则，否则模型答对了也会被去掉。"""
        url, calls = self.serve(*[answer(case) for case in CASES])
        client = ModelClient(url, "m")
        for case in CASES:
            with self.subTest(case=case["id"]):
                numbers, _ = try_patrol.run_case(case, client)
                self.assertEqual(numbers, case["expect"])
        self.assertEqual(len(calls), len(CASES))

    def test_all_correct(self):
        url, _ = self.serve(*[answer(case) for case in CASES])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.md"
            code, out, _ = self.run_main(url, "--output", str(path))
            report = path.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertIn("达到建议门槛", out)
        self.assertIn("不该提醒的 8 组：误报 0 组", report)
        self.assertIn("该提醒的 8 条：找出 8 条", report)
        self.assertNotIn("fake-key", report)

    def test_misses_and_false_alarms(self):
        url, _ = self.serve(reply("[]"))
        code, out, _ = self.run_main(url)
        self.assertEqual(code, 1)
        self.assertIn("没有达到建议门槛", out)
        self.assertIn("找出 0 条", out)
        url, _ = self.serve(reply('[{"编号": 1, "类型": "问题"}]'))
        code, out, _ = self.run_main(url, "--case", "answered-directly")
        self.assertEqual(code, 1)
        self.assertIn("误报 1 组", out)

    def test_failure_is_not_a_pass(self):
        """什么都没跑成时，误报也是 0，不能算通过。"""
        url, calls = self.serve(reply("不是清单"))
        code, out, err = self.run_main(url, "--case", "answered-directly")
        self.assertEqual((code, len(calls)), (1, 1))
        self.assertIn("调用失败 1 组", out)
        self.assertIn("没有达到建议门槛", out)

    def test_stops_after_repeated_failures(self):
        url, calls = self.serve((401, {}, {}))
        code, _, err = self.run_main(url)
        self.assertEqual((code, len(calls)), (1, 3))
        self.assertIn("已停止", err)

    def test_unknown_case_and_missing_config(self):
        self.assertEqual(self.run_main("https://model.example.com", "--case", "nope")[0], 2)
        self.assertEqual(self.run_main("")[0], 2)


if __name__ == "__main__":
    unittest.main()
