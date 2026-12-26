"""私聊问答的虚构用例与试跑脚本。用本地假服务，不评价模型答得好不好。"""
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

import try_private  # noqa: E402
from open_ai_coworker import ModelClient  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

CASES = try_private.load_cases()


class ScriptTest(FakeServerCase):
    def run_main(self, url, *args):
        out, err = io.StringIO(), io.StringIO()
        env = {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = try_private.main(["--model", "m", *args])
        return code, out.getvalue(), err.getvalue()

    def test_all_material_is_sent(self):
        """漏答若再出现，先排除材料没发出去：每条用例的材料都要原样发给模型。"""
        self.assertEqual(len({case["id"] for case in CASES}), len(CASES))
        url, calls = self.serve(reply("好的"))
        for case in CASES:
            with self.subTest(case=case["id"]):
                try_private.run_case(case, ModelClient(url, "m"))
                system, user = json.loads(calls[-1][2])["messages"]
                material = json.loads(user["content"])
                self.assertEqual(material["要回复的问题"], case["question"])
                self.assertEqual(
                    [(item["群"], item["内容"]) for item in material["团队情况"]],
                    [(item.get("group", "产品群"), item["content"]) for item in case["learned"]])
                memories = json.loads(system["content"].rpartition("\n")[2])
                self.assertEqual([item["内容"] for item in memories],
                                 [item["content"] for item in case.get("memories", [])])
                if case["topic"] == "答全":  # 要求说到的，材料里都有
                    sent = json.dumps([material["团队情况"], memories], ensure_ascii=False)
                    for options in case["include"]:
                        self.assertTrue(any(option in sent for option in options), options)

    def test_same_material_in_group(self):
        url, calls = self.serve(reply("好的"))
        case = next(case for case in CASES if case["id"] == "people-across-groups")
        try_private.run_case(case, ModelClient(url, "m"), in_group=True)
        system, user = json.loads(calls[-1][2])["messages"]
        self.assertIn("为工作群里的问题起草", system["content"])
        self.assertEqual([item["内容"] for item in json.loads(user["content"])["团队情况"]],
                         [item["content"] for item in case["learned"]])

    def test_report_counts_missed_answers(self):
        url, _ = self.serve(reply("个人电脑、云服务器或内网"), reply("个人电脑或云服务器"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.md"
            code, out, _ = self.run_main(
                url, "--case", "places-in-learned", "--repeat", "2", "--output", str(path))
            report = path.read_text(encoding="utf-8")
        self.assertEqual(code, 1)
        self.assertIn("符合 1/2 次", out)
        self.assertIn("第 2 次：没有出现：内网", report)
        self.assertNotIn("fake-key", report)

    def test_unrelated_and_made_up_answers_are_flagged(self):
        cases = {case["id"]: case for case in CASES}
        for case_id, bad, good in (
            ("only-what-is-asked", "赵小雨负责前端，周小明负责报表", "赵小雨负责"),
            ("conflict-memory-wins", "周四 17 点前，也可以周五 12 点前交", "周四 17 点前交"),
            ("nothing-recorded", "可以部署到云服务器", "这些群里没有看到部署位置"),
            # 下面几种是真实模型答过的写法：提到了内网却又否掉；转述后以团队记忆为准；没答案时反问位置
            ("places-memory-and-learned",
             "个人电脑或云服务器。有人提过内网，但和团队记忆不一致；以团队记忆为准",
             "个人电脑或云服务器。另外产品群提到部署到内网"),
            ("conflict-memory-wins", "每周五 12 点前交，不是周四 17 点",
             "周四 17 点前交。产品群有消息说周五 12 点前交，以团队记忆为准"),
            ("nothing-recorded", "依据不足，应该部署到内网", "具体能部署在哪里，我依据不足，不能确定"),
        ):
            self.assertTrue(try_private.problems(cases[case_id], bad), case_id)
            self.assertEqual(try_private.problems(cases[case_id], good), [], case_id)

    def test_failures(self):
        url, calls = self.serve((500, {"error": {"message": "x"}}))
        code, out, err = self.run_main(url)
        self.assertEqual(code, 1)
        self.assertIn("连续失败 3 次，已停止", err)
        self.assertEqual(self.run_main(url, "--case", "没有")[0], 2)


if __name__ == "__main__":
    unittest.main()
