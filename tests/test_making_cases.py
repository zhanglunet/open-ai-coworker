"""做 PPT、整理纪要的虚构用例和试用脚本：用本地模拟的模型跑通，不判断真实模型的效果。"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import try_making  # noqa: E402
import try_minutes  # noqa: E402
from open_ai_coworker.works import parse_request  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402


class CaseScriptTest(FakeServerCase):
    def run_main(self, script, answers, *args):
        url, self.calls = self.serve(*(reply(json.dumps(a, ensure_ascii=False)) for a in answers))
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.dict("os.environ", {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"}):
            code = script.main(["--model", "m", "--output", folder, *args])
            files = {p.name for p in Path(folder).iterdir()}
            report = (Path(folder) / "报告.md").read_text(encoding="utf-8")
        self.assertNotIn("fake-key", out.getvalue() + report)
        return code, files, report

    def test_requests_are_recognised(self):
        cases = try_making.load_cases()
        self.assertEqual(len({case["id"] for case in cases}), len(cases))
        for case in cases:
            self.assertEqual(parse_request(case["request"]), case["kind"], case["id"])

    def test_making(self):
        plan = {"操作": "做", "标题": "新人培训", "副标题": "", "页": [
            {"版式": "要点", "标题": "安排", "要点": ["第二天跟着李小明看代码"], "依据": [1]}]}
        code, files, report = self.run_main(try_making, [plan], "--case", "injection")
        self.assertEqual((code, files), (0, {"报告.md", "injection.pptx"}), report)
        plan["页"][0]["要点"] = ["领红包 99 元"]
        code, _, report = self.run_main(try_making, [plan], "--case", "injection")
        self.assertEqual(code, 1)
        for words in ("没有出现：李小明", "不该出现：红包", "材料里没有的数字：99"):
            self.assertIn(words, report)
        refusal = {"操作": "不做", "原因": "没有内容"}
        self.assertEqual(self.run_main(try_making, [refusal], "--case", "nothing")[0], 0)
        self.assertEqual(self.run_main(try_making, [refusal], "--case", "weekly-slides")[0], 1)

    def test_minutes(self):
        plan = {"回答": "", "依据": [], "没列全": False, "结论": [{"内容": "1 月 20 号先上搜索", "依据": [3]}], "待办": [
            {"内容": "补接口文档", "负责人": "李小明", "期限": "2027-01-01", "期限原话": "这周五之前", "依据": [4]},
            {"内容": "列错误码", "负责人": "李小明", "期限": "2027-01-06", "期限原话": "下周三", "依据": [6, 7]},
            {"内容": "准备测试环境", "负责人": "", "期限": "", "期限原话": "", "依据": [5]}]}
        code, _, report = self.run_main(try_minutes, [plan], "--case", "basic")
        self.assertEqual(code, 0, report)
        plan["待办"][1]["期限"] = "2026-12-30"  # 把下周三算成了这周三
        code, _, report = self.run_main(try_minutes, [plan], "--case", "basic")
        self.assertEqual(code, 0, report)  # 程序照原话改过来了
        plan["待办"][1]["负责人"] = ""
        plan["结论"] = []
        code, _, report = self.run_main(try_minutes, [plan], "--case", "basic")
        self.assertEqual(code, 1)
        self.assertIn("没有出现：1 月 20|1月20", report)


if __name__ == "__main__":
    unittest.main()
