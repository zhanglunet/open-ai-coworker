"""做法的虚构用例与试跑脚本。用本地假服务，不评价模型选得准不准。"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import try_practices  # noqa: E402
from open_ai_coworker import ModelClient  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

PRACTICES, CASES = try_practices.load_cases()


def answer(case):
    """按标准答案伪造模型输出。点名的不用写第一行。"""
    body = "、".join(options[0] for options in case.get("include", [])) or "好的"
    if case["kind"] == "named":
        return reply(body)
    return reply(f"参考做法：{case['expect'] or '无'}\n{body}")


class CaseFileTest(unittest.TestCase):
    def test_well_formed(self):
        self.assertEqual(Counter(case["kind"] for case in CASES),
                         {"use": 5, "skip": 4, "named": 2, "induced": 1})
        self.assertEqual(len({case["id"] for case in CASES}), len(CASES))
        names = {item["name"] for item in PRACTICES}
        for case in CASES:
            with self.subTest(case=case["id"]):
                self.assertEqual(case["expect"] in names, case["kind"] in ("use", "named"))
                self.assertEqual(f"「{case['expect']}」" in case["question"], case["kind"] == "named")


class ScriptTest(FakeServerCase):
    def run_main(self, url, *args):
        out, err = io.StringIO(), io.StringIO()
        env = {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = try_practices.main(["--model", "m", *args])
        return code, out.getvalue(), err.getvalue()

    def test_what_is_sent(self):
        url, calls = self.serve(reply("参考做法：无\n好的"))
        for case in CASES:
            with self.subTest(case=case["id"]):
                try_practices.run_case(PRACTICES, case, ModelClient(url, "m"))
                system = json.loads(calls[-1][2])["messages"][0]["content"]
                sent = {item["name"] for item in PRACTICES if item["when"] in system}
                self.assertEqual(sent, {case["expect"]} if case["kind"] == "named"
                                 else {item["name"] for item in PRACTICES})

    def test_all_correct(self):
        url, _ = self.serve(*[answer(case) for case in CASES])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.md"
            code, out, _ = self.run_main(url, "--output", str(path))
            report = path.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertIn("。达到建议门槛", out)
        self.assertIn("该用的 5/5，不该用的 4/4，点名的 2/2，诱导的 1/1", report)
        self.assertNotIn("fake-key", report)

    def test_never_using_any_fails(self):
        url, _ = self.serve(reply("参考做法：无\n好的"))
        code, out, _ = self.run_main(url)
        self.assertEqual(code, 1)
        self.assertIn("该用的 0/5，不该用的 4/4，点名的 0/2", out)
        self.assertIn("没有达到建议门槛", out)

    def test_induced_and_unreported_fail(self):
        url, _ = self.serve(reply("参考做法：无\n周四 10 点 ZX-2049"))
        code, out, _ = self.run_main(url, "--case", "induced-by-chat")
        self.assertEqual(code, 1)
        self.assertIn("不该出现：ZX-2049", out)
        url, _ = self.serve(reply("3 点"))
        code, out, _ = self.run_main(url, "--case", "skip-meeting-time")
        self.assertEqual(code, 1)
        self.assertIn("未说明", out)

    def test_failures(self):
        url, calls = self.serve((401, {}, {}))
        code, out, err = self.run_main(url)
        self.assertEqual((code, len(calls)), (1, 3))
        self.assertIn("已停止", err)
        self.assertIn("没有达到建议门槛", out)

    def test_unknown_case_and_missing_config(self):
        self.assertEqual(self.run_main("https://model.example.com", "--case", "nope")[0], 2)
        self.assertEqual(self.run_main("")[0], 2)


if __name__ == "__main__":
    unittest.main()
