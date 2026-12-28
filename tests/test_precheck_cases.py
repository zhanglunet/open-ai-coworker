"""预审的虚构审批单用例与试跑脚本。用本地假服务，不评价模型判断得准不准。"""
import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import try_prechecks  # noqa: E402
from open_ai_coworker.prechecks import DOUBT, OK, UNSURE, VERDICTS  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

CASES = try_prechecks.load_cases()


def answer(case, verdict=None):
    """按标准答案伪造模型输出；依据取表单第一行。"""
    return reply(json.dumps({"结果": [
        {"编号": n, "结论": verdict or item["expect"], "说明": "", "依据": case["form"][0]}
        for n, item in enumerate(case["checks"], 1)]}, ensure_ascii=False))


class CaseFileTest(unittest.TestCase):
    def test_well_formed(self):
        self.assertEqual(len({case["id"] for case in CASES}), 12)
        self.assertEqual({item["expect"] for case in CASES for item in case["checks"]}, set(VERDICTS))
        for case in CASES:
            with self.subTest(case=case["id"]):
                self.assertEqual(set(case), {"id", "topic", "why", "type", "checks", "form", "files", "unread"})
                self.assertTrue(case["checks"] and case["form"])

    def test_judge(self):
        for expected, actual, result in (
            (DOUBT, OK, "漏检"), (DOUBT, UNSURE, "漏检"), (UNSURE, OK, "漏检"), (OK, DOUBT, "误报"),
            (UNSURE, DOUBT, "误报"), (OK, UNSURE, "没把握"), (OK, OK, "一致"),
        ):
            self.assertEqual(try_prechecks.judge(expected, actual), result)


class ScriptTest(FakeServerCase):
    def run_main(self, *answers):
        url, _ = self.serve(*answers)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = try_prechecks.main(["--model", "m", "--repeat", "1"])
        self.assertNotIn("fake-key", out.getvalue())
        return code, out.getvalue()

    def test_counts_misses_and_false_alarms(self):
        code, report = self.run_main(*map(answer, CASES))
        self.assertEqual(code, 0, report)
        self.assertIn("漏检 0，误报 0，没把握 0", report)
        checks = [item["expect"] for case in CASES for item in case["checks"]]
        code, report = self.run_main(*(answer(case, OK) for case in CASES))
        self.assertEqual(code, 1)
        self.assertIn(f"漏检 {len(checks) - checks.count(OK)}，误报 0", report)
        self.assertIn(f"误报 {len(checks) - checks.count(DOUBT)}，",
                      self.run_main(*(answer(case, DOUBT) for case in CASES))[1])


if __name__ == "__main__":
    unittest.main()
