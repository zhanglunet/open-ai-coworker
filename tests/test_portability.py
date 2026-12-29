"""导出和导入：带什么、不带什么，格式往返，比对，批准后才写入。飞书为本地模拟。"""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import bundle, importing  # noqa: E402
from open_ai_coworker.cli import Store  # noqa: E402
from open_ai_coworker.feishu import approval_card  # noqa: E402
from open_ai_coworker.web_data import View  # noqa: E402
from test_approvals import ApprovalCase  # noqa: E402
from test_drafting import MODEL  # noqa: E402

GROUPS = ("--external-groups", "g-out", "--groups", "g1,g2,g-secret,g-out", *MODEL, "--model-groups", "g1,g2",
          "--patrol-groups", "g1")
TRICKY = "第一行\n# 像标题\n\\# 带反斜杠\n\n  缩进\n- 像列表\n步骤：像字段"


class PortCase(ApprovalCase):
    def setUp(self):
        super().setUp()
        self.init("--force", *GROUPS)
        self.file = self.dir / "out.md"

    def run_cli(self, *args, code=0, store=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(self.cli(*args), code, out.getvalue())
        return out.getvalue()

    def teach(self, name="客诉回复", when="有人投诉", steps="1. 复述问题", group="g1"):
        return self.store.practices.adopt(
            f"om_{name}_{group}", {"name": name, "when": when, "steps": steps, "group_id": group},
            "王经理", self.store.load_onboarding().profile)

    def fill(self):
        self.store.requirements.set(TRICKY, "王经理")
        self.store.memory.add("rule", "周报周四交", "王经理")
        self.store.memory.add("fact", TRICKY, "王经理", source_group="g1")
        self.store.memory.add("skill", "先核对日期", "王经理", source_group="g2")
        self.teach(steps=TRICKY)
        self.store.schedules.add("晨报", "g1", "09:00", "1-5", TRICKY, "admin")
        self.store.schedules.add("巡检", "g1", "10:00", "1,3", "", "admin", patrol=True)

    def package(self, body):
        self.file.write_text(f"{bundle.TITLE}\n\n{body}\n", encoding="utf-8")
        return str(self.file)

    def rows(self, body, replace=False, **groups):
        return self.store.imports.plan(
            bundle.parse(bundle.clean(f"{bundle.TITLE}\n\n{body}")[0]), self.store.load_onboarding().profile,
            groups or {"群1": "g1"}, replace)


class FormatTest(unittest.TestCase):
    def test_round_trip(self):
        items = [
            {"type": "requirements", "group": "", "content": TRICKY},
            {"type": "memory", "group": "", "kind": "rule", "content": TRICKY},
            {"type": "memory", "group": "群1", "kind": "fact", "content": "b"},
            {"type": "practice", "group": "群1", "name": "客诉（急）", "when": "w\n步骤：先核对\n\\步骤: x", "steps": TRICKY},
            {"type": "schedule", "group": "群2", "name": "晨报", "time": "09:00", "days": [1, 3],
             "patrol": False, "prompt": TRICKY},
            {"type": "schedule", "group": "群2", "name": "巡检", "time": "09:00", "days": list(range(1, 8)),
             "patrol": True, "prompt": ""},
        ]
        self.assertEqual(bundle.parse(bundle.render(items)), items)

    def test_template_is_valid(self):
        items = bundle.parse((ROOT / "docs/import-template.md").read_text(encoding="utf-8"))
        self.assertEqual({item["type"] for item in items}, set(bundle.NAMES))
        self.assertIn("3 个工作日", next(i for i in items if i["content"].startswith("问："))["content"])

    def test_bad_files_name_the_line(self):
        for body, message in {
            "## 授权\n- x": "第 3 行：不认识「授权」",
            "## 团队记忆\n- x": "三级标题",
            "## 团队记忆\n### 秘密\n- x": "「秘密」",
            "## 团队记忆\n### 规则\nx": "- ",
            "## 做法\n### a\n来源群：群1\n步骤：x": "什么时候用",
            "## 定时任务\n### a\n发到：群1\n时间：9点\n星期：1\n内容：群内巡检": "HH:MM",
            "## 工作要求\nx\n### y": "反斜杠",
            "## 工作要求\nx\n## 工作要求\ny": "写了两次",
            "只有说明": "没有可以导入",
        }.items():
            with self.subTest(body), self.assertRaisesRegex(ValueError, message):
                bundle.parse(f"{bundle.TITLE}\n\n{body}")
        with self.assertRaisesRegex(ValueError, "第一行"):
            bundle.parse("## 工作要求\nx")
        with self.assertRaisesRegex(ValueError, "先升级"):
            bundle.parse("# AI 同事内容包（格式 2）\n## 工作要求\nx")

    def test_invisible_characters_removed(self):
        self.assertEqual(bundle.clean("a\u200bb\u202ec\U000e0041\r\nd\te"), ("abc\nd\te", 3))

    def test_secret_like(self):
        for text in ("密码是 abc123", "初始密码 Abc12345", "to" + "ken=abcd", "oc_" + "a1b2c3d4e5f6a7b8",
                     "https://u:p" + "@host/x", "Ab1" * 8):
            self.assertTrue(bundle.secret_like(text), text)
        for text in ("忘记密码请找行政重置", "密码是向行政申请的", "订单号 12345678", "on-call-rotation-2026",
                     "https://help.example.com/how-to-reset"):
            self.assertFalse(bundle.secret_like(text), text)


class ExportTest(PortCase):
    def export(self, *args, code=0):
        self.file.unlink(missing_ok=True)
        out = self.run_cli("export", "--out", str(self.file), *args, code=code)
        return out, self.file.read_text(encoding="utf-8") if self.file.exists() else ""

    def test_isolated_groups_secrets_and_people_left_out(self):
        self.fill()
        add = self.store.memory.add
        add("fact", "敏感内容甲", "x", source_group="g-secret")
        add("fact", "外部内容乙", "x", source_group="g-out")
        add("fact", "旧群内容丙", "x", source_group="g-gone")
        add("fact", "后台密码是 abc12345", "x")
        add("fact", "李小明负责发布", "x")
        add("fact", "找前台 13800138000", "x")
        add("fact", "关联到人的丁", "x", about_person_ref="某人")
        old = add("rule", "旧规则戊", "x")
        self.store.memory.correct(old["id"], "新规则己", "x")
        self.teach("敏感做法", group="g-secret")
        out, text = self.export()
        for hidden in ("甲", "乙", "丙", "abc12345", "李小明", "13800138000", "丁", "戊", "敏感做法", "王经理",
                       "g1", "g2", "g-secret"):
            self.assertNotIn(hidden, text)
        self.assertIn("新规则己", text)
        self.assertIn("没有带的 8 条", out)
        for reason in ("敏感群", "外部人员", "不在白名单", "密钥", "--include-people", "「群1」是 g1"):
            self.assertIn(reason, out)
        for content in ("甲", "乙", "abc12345", "李小明"):
            self.assertNotIn(content, out)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        entry = self.store.audit.tail(1)[0]
        self.assertEqual(entry["action"], "content.export")
        self.assertIn("withheld=8", entry["detail"])
        _, text = self.export("--include-people")
        for shown in ("李小明", "13800138000", "丁"):
            self.assertIn(shown, text)
        for hidden in ("甲", "乙", "丙", "abc12345"):
            self.assertNotIn(hidden, text)

    def test_scope(self):
        self.fill()
        _, text = self.export("--only", "团队记忆", "--groups", "通用")
        self.assertEqual([i["content"] for i in bundle.parse(text)], ["周报周四交"])
        _, text = self.export("--groups", "g2")
        self.assertEqual([i["content"] for i in bundle.parse(text)], ["先核对日期"])
        for args in (("--only", "授权"), ("--groups", "g-secret"), ("--groups", "g-out"), ("--groups", "nope")):
            out, text = self.export(*args, code=1)
            self.assertIn("导出失败", out)
            self.assertEqual(text, "")

    def test_what_cannot_be_imported_is_not_exported(self):
        self.store.memory.add("fact", "长" * 2000, "x")
        self.store.memory.add("fact", "超" * 2001, "x")
        out, text = self.export()
        self.assertIn("超过 2000 字", out)
        self.assertEqual([i["content"] for i in bundle.parse(text)], ["长" * 2000])
        with mock.patch("open_ai_coworker.cli.MAX_FILE_BYTES", 5000):
            out, text = self.export(code=1)
        self.assertIn("分几次导出", out)
        self.assertEqual(text, "")

    def test_never_overwrites_and_empty(self):
        out, text = self.export(code=1)
        self.assertIn("没有能导出", out)
        self.fill()
        self.file.write_text("原有", encoding="utf-8")
        self.run_cli("export", "--out", str(self.file), code=1)
        self.assertEqual(self.file.read_text(encoding="utf-8"), "原有")


class CompareTest(PortCase):
    def statuses(self, *args, **kwargs):
        return [row["status"] for row in self.rows(*args, **kwargs)]

    def test_memory(self):
        self.store.memory.add("rule", "周报每周四 17 点前交", "x", source_group="g1")
        self.store.memory.add("rule", "周报每周五 17 点前交到敏感处", "x", source_group="g-secret")
        rows = self.rows("## 团队记忆\n### 规则（群1）\n- 周报每周四17点前交\n- 周报每周五 17 点前交\n- 周报每周五 17 点前交\n- 别的事")
        self.assertEqual([r["status"] for r in rows], ["duplicate", "new", "duplicate", "new"])
        self.assertIn("互相矛盾", rows[1]["note"])
        self.assertNotIn("敏感处", json.dumps(rows, ensure_ascii=False))
        self.assertEqual(rows[3]["note"], "")

    def test_withdrawn_before_is_flagged(self):
        entry = self.store.memory.add("rule", "周报周四交", "x")
        self.store.memory.withdraw(entry["id"])
        row = self.rows("## 团队记忆\n### 规则\n- 周报周四交")[0]
        self.assertEqual(row["status"], "new")
        self.assertIn("以前撤回过", row["note"])

    def test_group_must_be_mapped_and_ordinary(self):
        body = "## 团队记忆\n### 规则（群1）\n- x"
        for groups, message in (({"群2": "g1"}, "--map 群1"), ({"群1": "nope"}, "白名单"),
                                ({"群1": "g-secret"}, "敏感群"), ({"群1": "g-out"}, "外部人员")):
            row = self.rows(body, **groups)[0]
            self.assertEqual(row["status"], "blocked")
            self.assertIn(message, row["note"])

    def test_practice_and_requirements_conflicts(self):
        self.teach()
        self.store.requirements.set("旧要求", "王经理")
        same = "## 做法\n### 客诉回复\n来源群：群1\n什么时候用：有人投诉\n步骤：\n1. 复述问题"
        self.assertEqual(self.statuses(same), ["duplicate"])
        changed = same.replace("复述", "记录") + "\n## 工作要求\n新要求"
        self.assertEqual(self.statuses(changed), ["conflict"] * 2)
        rows = self.rows(changed, replace=True)
        self.assertEqual([r["status"] for r in rows], ["replace"] * 2)
        self.assertIn("复述问题", rows[0]["note"])
        self.assertIn("旧要求", rows[1]["note"])
        # 别的普通群已有同名的、同一个文件里两套同名的、超过数量上限的
        self.assertEqual(self.statuses(changed, 群1="g2")[0], "blocked")
        twice = same.replace("客诉回复", "甲") + "\n" + same.replace("客诉回复", "甲").replace("## 做法\n", "").replace("复述", "记")
        self.assertEqual(self.statuses(twice), ["new", "blocked"])
        many = "## 做法\n" + "\n".join(
            f"### 做法{n}\n来源群：群1\n什么时候用：w\n步骤：{n}" for n in range(10))
        self.assertEqual(self.statuses(many), ["new"] * 9 + ["blocked"])

    def test_schedule_needs_existing_grants(self):
        body = "## 定时任务\n### 晨报\n发到：群1\n时间：09:00\n星期：1-5\n内容：{}"
        prompt = body.format("按要求起草\n要求：写晨报")
        self.assertEqual(self.statuses(prompt), ["new"])
        self.assertEqual(self.statuses(body.format("群内巡检"), 群1="g2"), ["blocked"])
        self.store.schedules.add("晨报", "g1", "09:00", "1-5", "写晨报", "admin")
        self.assertEqual(self.statuses(prompt), ["duplicate"])
        self.assertEqual(self.statuses(prompt.replace("写晨报", "别的"), replace=True), ["conflict"])
        self.init("--force")
        self.assertEqual(self.statuses(prompt), ["blocked"])

    def test_secret_and_too_long(self):
        self.assertEqual(self.statuses(
            "## 团队记忆\n### 规则\n- 后台密码是 abc12345\n- " + "长" * 2001), ["blocked"] * 2)


class ApproveTest(PortCase):
    BODY = "## 工作要求\n新要求\n## 团队记忆\n### 规则\n- 通用规则\n### 事实（群1）\n- 群里的事"

    def submit(self, body=BODY, replace=False):
        batches = self.store.imports.submit(self.rows(body, replace), "包.md", "admin")
        return batches[0]

    def click(self, ticket, decision="approve", open_id="ou_wang"):
        return self.store.approvals.decide(ticket.request["id"], decision, open_id, "ev_1")

    def contents(self):
        return [entry["content"] for entry in self.store.memory.list()]

    def test_card_only_supervisor_and_nothing_before(self):
        batch = self.submit()
        ticket = self.store.approvals.create_import(batch["id"], "admin")
        text = "\n".join(ticket.lines)
        for shown in ("包.md", "新要求", "通用规则", "群里的事", "来源群 g1", "各内部群都能用", "127.0.0.1"):
            self.assertIn(shown, text)
        self.assertFalse(self.click(ticket, open_id="ou_li").decided)
        self.assertEqual((self.contents(), self.store.requirements.text()), ([], ""))
        self.assertTrue(self.click(ticket).approved)
        self.assertEqual(self.contents(), ["通用规则", "群里的事"])
        self.assertEqual([e["source_group"] for e in self.store.memory.list()], [None, "g1"])
        self.assertEqual(self.store.requirements.text(), "新要求")
        self.assertTrue(self.store.requirements.current()["verified"])
        self.assertFalse(self.click(ticket).decided)
        self.assertEqual(len(self.contents()), 2)
        entry = self.store.audit.tail(1)[0]
        self.assertEqual((entry["action"], entry["actor"], entry["auth"]), ("import.approve", "王经理", "verified"))
        self.assertNotIn("通用规则", json.dumps(self.store.audit.all(), ensure_ascii=False))

    def test_reject(self):
        ticket = self.store.approvals.create_import(self.submit()["id"], "admin")
        self.assertTrue(self.click(ticket, "reject").decided)
        self.assertEqual(self.contents(), [])

    def test_changed_since_submitted_voids_card(self):
        batch = self.submit()
        ticket = self.store.approvals.create_import(batch["id"], "admin")
        self.store.requirements.set("期间改的", "王经理")
        self.assertIn("重新导入", self.click(ticket).message)
        self.assertEqual((self.contents(), self.store.requirements.text()), ([], "期间改的"))
        with self.assertRaisesRegex(ValueError, "重新导入"):
            self.store.approvals.create_import(batch["id"], "admin")

    def test_group_turned_sensitive_before_approval(self):
        ticket = self.store.approvals.create_import(self.submit()["id"], "admin")
        self.init("--force", "--sensitive-groups", "g1")
        self.assertFalse(self.click(ticket).decided)
        self.assertEqual(self.contents(), [])

    def test_interrupted_write_resumes_without_duplicates(self):
        body = self.BODY + ("\n## 做法\n### 甲\n来源群：群1\n什么时候用：w\n步骤：s"
                            "\n## 定时任务\n### 晨报\n发到：群1\n时间：09:00\n星期：1-7\n内容：按要求起草\n要求：写")
        ticket = self.store.approvals.create_import(self.submit(body)["id"], "admin")
        write, calls = self.store.imports._write, []

        def broken(*args):
            calls.append(write(*args))
            if len(calls) == 5:
                raise ValueError("磁盘满")
            return calls[-1]

        self.store.imports._write = broken
        self.assertFalse(self.click(ticket).decided)
        self.store.imports._write = write
        self.assertIn("写到一半", self.click(ticket, "reject").message)
        self.assertTrue(self.click(ticket).approved)
        self.assertEqual(len(self.contents()), 2)
        self.assertEqual(len(self.store.practices.list()), 1)
        self.assertEqual(len(self.store.requirements.list()), 1)
        self.assertEqual([t["enabled"] for t in self.store.schedules.list()], [False])

    def test_resume_checks_what_is_left(self):
        """写到一半时群改成敏感群、工作要求被改过：剩下的不写，可以取消。"""
        for change in (lambda: self.init("--force", "--sensitive-groups", "g1"),
                       lambda: self.store.requirements.set("期间改的", "王经理")):
            self.init("--force", *GROUPS)
            body = "## 团队记忆\n### 规则\n- 通用规则{0}\n### 事实（群1）\n- 群里的事{0}\n## 工作要求\n新要求{0}".format(
                len(self.store.imports.list()))
            batch = self.submit(body, replace=True)
            ticket = self.store.approvals.create_import(batch["id"], "admin")
            write, count = self.store.imports._write, len(self.contents())
            self.store.imports._write = lambda *args: write(*args) if args[0].endswith("-1") else int("磁盘满")
            self.assertFalse(self.click(ticket).decided)
            self.store.imports._write = write
            change()
            before = self.store.requirements.text()
            self.assertIn("import cancel", self.click(ticket).message)
            self.assertEqual((len(self.contents()), self.store.requirements.text()), (count + 1, before))
            self.assertIn("1 条保留", self.run_cli("import", "cancel", batch["id"]))

    def test_resume_does_not_mistake_others_for_its_own(self):
        """没写成就中断、期间别人另外加了一样的：不再写第二份。自己写成的，撤回后也不再写。"""
        body = "## 定时任务\n### 晨报\n发到：群1\n时间：09:00\n星期：1-7\n内容：按要求起草\n要求：写"
        batch = self.submit(body)
        ticket = self.store.approvals.create_import(batch["id"], "admin")
        with mock.patch.object(self.store.schedules, "add", side_effect=ValueError("磁盘满")):
            self.assertFalse(self.click(ticket).decided)
        self.store.schedules.add("晨报", "g1", "09:00", "1-7", "写", "admin")
        self.assertIn("import cancel", self.click(ticket).message)
        self.assertEqual([t["enabled"] for t in self.store.schedules.list()], [True])

        batch = self.submit("## 团队记忆\n### 规则\n- 通用规则")
        ticket = self.store.approvals.create_import(batch["id"], "admin")
        write = self.store.imports._write
        with mock.patch.object(self.store.imports, "_write", side_effect=lambda *args: int(write(*args) + "x")):
            self.assertFalse(self.click(ticket).decided)
        self.store.memory.withdraw_proposal(f"import-{batch['id']}-1")
        self.assertTrue(self.click(ticket).approved)
        self.assertEqual(self.contents(), [])

    def test_interrupted_requirements_leave_nothing_pending(self):
        """工作要求一步写入：没写成就什么都不留，写成了、没记下进度的，再批准不会写两遍。"""
        for after_write in (False, True):
            batch = self.submit(f"## 工作要求\n新要求{after_write}", replace=True)
            ticket = self.store.approvals.create_import(batch["id"], "admin")
            versions, add = len(self.store.requirements.list()), self.store.requirements._add

            def broken(*args, **kwargs):
                if after_write:
                    add(*args, **kwargs)
                raise ValueError("磁盘满")

            with mock.patch.object(self.store.requirements, "_add", side_effect=broken):
                self.assertFalse(self.click(ticket).decided)
            self.assertIsNone(self.store.requirements.pending())
            self.assertTrue(self.click(ticket).approved)
            self.assertEqual(self.store.requirements.text(), f"新要求{after_write}")
            self.assertEqual(len(self.store.requirements.list()), versions + 1)

    def test_new_warning_voids_card(self):
        batch = self.submit("## 团队记忆\n### 规则\n- 周报周四交")
        ticket = self.store.approvals.create_import(batch["id"], "admin")
        self.store.memory.add("rule", "周报周五交", "x")
        self.assertIn("互相矛盾", self.click(ticket).message)
        self.assertEqual(self.contents(), ["周报周五交"])

    def test_similar_items_across_batches(self):
        """同一个文件里相近的几条分在几批，逐批批准不会互相作废。"""
        with mock.patch.object(importing, "MAX_BATCH_ITEMS", 1):
            batches = self.store.imports.submit(
                self.rows("## 团队记忆\n### 规则\n- 周报周四交\n- 周报周五交\n- 周报周三交"), "包.md", "admin")
        tickets = [self.store.approvals.create_import(b["id"], "admin") for b in batches]
        self.assertTrue(self.click(tickets[0]).approved)
        self.assertTrue(self.click(tickets[1]).approved)
        self.assertTrue(self.click(tickets[2]).approved)

    def test_long_file_split_into_cards_that_fit(self):
        body = "## 团队记忆\n### 规则\n" + "\n".join(
            f"- {chr(0x4e00 + n) * 900}\"\"\\\\" for n in range(30))
        batches = self.store.imports.submit(self.rows(body), "包.md", "admin")
        self.assertGreater(len(batches), 2)
        self.assertEqual(sum(len(b["rows"]) for b in batches), 30)
        for batch in batches:
            ticket = self.store.approvals.create_import(batch["id"], "admin")
            approval_card("t", ticket.lines, "x" * 22, "批准")  # 超长会抛错
            self.assertTrue(self.click(ticket).approved)
        self.assertEqual(len(self.contents()), 30)

    def test_waiting_in_dashboard(self):
        self.submit()
        self.assertIn("导入 3 条内容", [w.title for w in View(self.store).waiting()])


class CommandTest(PortCase):
    def test_new_coworker_from_export(self):
        self.fill()
        self.run_cli("export", "--out", str(self.file))
        exported = self.file.read_text(encoding="utf-8")
        package, old_dir = str(self.file), self.dir
        self.dir = old_dir / "new"
        self.init("--groups", "n1,n2", "--sensitive-groups", "", *MODEL, "--model-groups", "n1", active=False)
        maps = ("--map", "群1=n1", "--map", "群2=n2")
        self.run_cli("import", "submit", package, *maps, code=1)  # 还没入职
        self.activate()
        out = self.run_cli("import", "preview", package, *maps)
        self.assertIn("没有授权巡检", out)
        store = Store(str(self.dir))
        self.assertEqual(store.imports.list(), [])
        self.run_cli("import", "submit", package, *maps)
        batch = store.imports.list()[0]["id"]
        self.run_cli("import", "approve", batch, "--by", "李小明", code=1)
        self.assertEqual(store.memory.list(), [])
        self.assertIn("暂停", self.run_cli("import", "approve", batch, "--by", "王经理"))
        for action in (("list",), ("show", batch)):
            self.run_cli("import", *action)
        self.run_cli("import", "cancel", batch, code=1)
        # 除了没有授权的巡检，再导出一次内容一样
        profile = store.load_onboarding().profile
        self.assertEqual((profile.patrol_groups, profile.model_groups), ([], ["n1"]))
        again = old_dir / "again.md"
        self.run_cli("export", "--out", str(again))
        expected = [i for i in bundle.parse(exported) if not i.get("patrol")]
        self.assertEqual(bundle.parse(again.read_text(encoding="utf-8")), expected)

    def test_feishu_mode_needs_card(self):
        self.bind("部门负责人", "ou_dept")
        batch = self.store.imports.submit(self.rows("## 团队记忆\n### 规则\n- x"), "包.md", "admin")[0]
        self.init("--force", *GROUPS, "--department-approver", "部门负责人", active=False)
        self.assertEqual(self.cli("auth", "set", "feishu"), 0)
        self.assertIn("只接受", self.run_cli("import", "approve", batch["id"], "--by", "王经理", code=1))
        self.assertEqual(self.store.memory.list(), [])

    def test_cancel_and_bad_input(self):
        package = self.package("## 团队记忆\n### 规则\n- x\u200b")
        self.assertIn("1 个看不见的字符", self.run_cli("import", "submit", package))
        batch = self.store.imports.list(importing.PENDING)[0]["id"]
        self.run_cli("import", "cancel", batch)
        self.run_cli("import", "approve", batch, "--by", "王经理", code=1)
        self.assertEqual(self.store.memory.list(), [])
        self.run_cli("import", "submit", package, "--map", "群1", code=1)
        self.run_cli("import", "show", "nope", code=1)
        self.file.write_bytes(b"\xff\xfe\x00")
        self.run_cli("import", "preview", package, code=1)
        self.file.write_text("x" * (bundle.MAX_FILE_BYTES + 1), encoding="utf-8")
        self.run_cli("import", "preview", package, code=1)


if __name__ == "__main__":
    unittest.main()
