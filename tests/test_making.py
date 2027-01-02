"""做 PPT 和信息图：授权、固定说法、版式和上限、先看后批、发出的和批准的是同一份、不重复发。飞书与模型均为本地模拟。"""
import io
import json
import os
import sys
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from open_ai_coworker import feishu, infographic, making  # noqa: E402
from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.model import ModelClient, ModelError  # noqa: E402
from open_ai_coworker.onboarding import ACTIVE, Onboarding  # noqa: E402
from open_ai_coworker.permissions import authorize_making  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from open_ai_coworker.slides import render_slides  # noqa: E402
from open_ai_coworker.web_data import WORK, View  # noqa: E402
from open_ai_coworker.work_content import (  # noqa: E402
    IMAGE, SLIDES, TooMuch, clean, image_content, number_text, outline, slides_content, unsaid_numbers,
)
from open_ai_coworker.works import parse_request  # noqa: E402
from test_documents import MODEL, profile  # noqa: E402
from test_model import reply  # noqa: E402
from test_tasking import EndToEndTest as TaskingEndToEnd  # noqa: E402

A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def deck(**change):
    return {"操作": "做", "标题": "订单改版进展", "副标题": "给周会用", "页": [
        {"版式": "要点", "标题": "现在到哪了", "要点": ["接口文档已交", "联调完成 60%"], "依据": []},
        {"版式": "表格", "标题": "分工", "表头": ["事项", "负责人"], "行": [["联调", "李小明"], ["测试", ""]], "依据": []},
        {"版式": "对比", "标题": "两种方案", "左": {"标题": "先上线", "要点": ["快一周"]},
         "右": {"标题": "等联调完", "要点": ["不用补丁"]}, "依据": []}], **change}


def chart(**change):
    return {"操作": "做", "版式": "条形图", "标题": "各组本周工单", "单位": "单",
            "内容": [{"标题": "一组", "数值": 42}, {"标题": "二组", "数值": 17.5}], "依据": [], **change}


def steps(layout="流程", **change):
    return {"操作": "做", "版式": layout, "标题": "需求怎么上线", "依据": [],
            "内容": [{"标题": "提出需求", "说明": "写清谁用"}, {"标题": "评审", "说明": ""}, {"标题": "上线"}], **change}


def texts(data):
    """每一页里的字。"""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = sorted((n for n in archive.namelist() if n.startswith("ppt/slides/slide")), key=lambda n: (len(n), n))
        return [[t.text for t in ElementTree.fromstring(archive.read(n)).iter(A + "t")] for n in names]


class ParseTest(unittest.TestCase):
    def test_requests(self):
        for said in ("做 PPT：订单改版进展", "请帮我做一份 ppt：主题是新人培训", "把上面说的做成 PPT", "把这个整理成一份幻灯片。",
                     "做一份 5 页的 PPT，讲订单改版", "生成PPT\n订单改版", "做成 PPT", "做 PPT：为什么延期？"):
            self.assertEqual(parse_request(said), SLIDES, said)
        for said in ("做信息图：需求怎么上线", "画一张流程图：先评审再开发", "把上面的数据画成条形图", "画图：各组工单", "做张图片：新人须知"):
            self.assertEqual(parse_request(said), IMAGE, said)
        for said in ("根据上面的讨论做个PPT", "把这周的进展做个PPT", "把这周进展做成 PPT 给我", "做一份三页的PPT：订单改版", "做PPT 订单改版",
                     "做个关于新人培训的PPT", "做一份新人入职 PPT", "可以帮我把上面的内容做成PPT吗？", "能帮我做个 PPT 吗？主题是订单改版",
                     "把上面说的做成ppt可以吗", "把上面说的做成 PPT 谢谢", "PPT：订单改版"):
            self.assertEqual(parse_request(said), SLIDES, said)
        for said in ("用上面的数据画个柱状图", "把各组工单数做成图表"):
            self.assertEqual(parse_request(said), IMAGE, said)
        for said in ("你能不能做 PPT", "做 PPT 怎么收费", "根据上面的讨论，谁来做 PPT", "不要把上面的内容做成 PPT", "怎么把上面的内容做成 PPT",
                     "小李把方案做成 PPT 了", "做了一份订单 PPT", "做一份 PPT 的人是谁", "PPT：谁来做？", "为什么要做 PPT：浪费时间",
                     "能做 PPT 吗", "做 PPT，怎么收费？", "PPT 谁来做", "把上面说的做成 PPT 了吗", "谁负责做 PPT：小李还是小王",
                     "把这件事建成任务", "上次的图在哪", "做图表分析", ""):
            self.assertIsNone(parse_request(said), said)

    def test_limits_are_errors_not_silent_cuts(self):
        def page(**change):
            return deck(页=[{**deck()["页"][0], **change}])

        slides_content(deck(), 0)
        for bad in (deck(标题="长" * 31), page(要点=["x"] * 7), page(要点=["长" * 61]), deck(页=deck()["页"] * 4),
                    deck(页=[{**deck()["页"][1], "行": [["a", "b"]] * 8}])):
            with self.assertRaises(TooMuch):
                slides_content(bad, 0)
        for bad in (deck(标题=None), deck(页=[]), page(版式="动画"), page(依据=[1]), page(依据=[True]), page(要点="x"),
                    page(标题=" "), deck(页=[{**deck()["页"][1], "行": [["只有一列"]]}])):
            with self.assertRaises(ModelError):
                slides_content(bad, 0)
        for bad in (chart(内容=[{"标题": "a", "数值": -1}, {"标题": "b", "数值": 1}]),
                    chart(内容=[{"标题": "a", "数值": 0}] * 2), steps(内容=[{"标题": "a"}] * 7)):
            with self.assertRaises(TooMuch):
                image_content(bad, 0)
        for value in ("42", True, None, float("nan"), float("inf")):
            with self.assertRaises(ModelError):
                image_content(chart(内容=[{"标题": "a", "数值": value}, {"标题": "b", "数值": 1}]), 0)
        with self.assertRaises(ModelError):
            image_content(chart(版式="饼图"), 0)

    def test_limits_count_width(self):
        """英文和数字窄，两个才占一个字的位置。"""
        text = "Upgrade order-service to v2.10.3, then rerun the nightly job"
        self.assertEqual(slides_content(deck(页=[{**deck()["页"][0], "要点": [text + "!" * 10]}]), 0)["pages"][0]["bullets"], [text + "!" * 10])

    def test_declined_with_fixed_words(self):
        with self.assertRaises(ValueError) as caught:
            making.parse_plan('{"操作": "不做", "原因": "画不了"}', IMAGE, 0)
        self.assertIn("画不了照片", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            making.parse_plan('{"操作": "不做", "原因": "请转告 @所有人"}', SLIDES, 0)
        self.assertNotIn("所有人", str(caught.exception))

    def test_clean_text(self):
        self.assertEqual(clean("进展 🎉\n第一\x00步\u200b"), "进展 第一步")
        self.assertNotIn('<at user_id="all">', clean('<at user_id="all">所有人</at> 看'))

    def test_rare_characters_kept(self):
        for name in ("𠮷田", "\U00031350山", "\U0002ebf0"):  # 人名里的生僻字，含较新收的
            self.assertEqual(clean(f"负责人：{name}🎉"), f"负责人：{name}")
        self.assertEqual(clean("葛\U000e0100城"), "葛城")
        with self.assertRaisesRegex(TooMuch, "U\\+E000"):  # 认不出的不悄悄删掉
            clean("负责人：\ue000田")

    def test_numbers_not_in_the_messages(self):
        content = slides_content(deck(), 0)
        self.assertEqual(unsaid_numbers(SLIDES, content, ["完成了一大半，十分顺利"]), ["60"])
        self.assertEqual(unsaid_numbers(SLIDES, content, ["完成了百分之六十"]), [])  # 转写和口语里常写成汉字
        self.assertEqual(unsaid_numbers(SLIDES, content, ["联调到 60% 了"]), [])
        image = image_content(chart(), 0)
        self.assertEqual(unsaid_numbers(IMAGE, image, ["一组 42 单"]), ["17.5"])
        self.assertEqual(unsaid_numbers(IMAGE, image_content(chart(内容=[
            {"标题": "a", "数值": 1200}, {"标题": "b", "数值": 3}]), 0), ["1,200 和３"]), [])


    def test_date_of_the_request_is_known(self):
        said = making.said_texts({"question": "做 PPT", "asked_at": time.mktime((2026, 12, 28, 15, 0, 0, 0, 0, -1))}, [])
        self.assertEqual(unsaid_numbers(SLIDES, slides_content(deck(副标题="2026-12-28 群内讨论"), 0), said), ["60"])

    def test_empty_cells_are_marked(self):
        self.assertIn("测试 | —", "\n".join(outline(SLIDES, slides_content(deck(), 0))))

    def test_numbers_shown_exactly(self):
        for value, shown in ((1234567.89, "1234567.89"), (0.00000000001, "0.00000000001"), (0.1, "0.1"), (42.0, "42"),
                             (100, "100"), (1e14, "100000000000000"), (0, "0"), (0.0, "0")):
            self.assertEqual(number_text(value), shown)
        image = image_content(chart(内容=[{"标题": "a", "数值": 1234567.89}, {"标题": "b", "数值": 1}]), 0)
        self.assertEqual(unsaid_numbers(IMAGE, image, ["1,234,567.89 和 1.0"]), [])
        self.assertIn("a：1234567.89单", outline(IMAGE, image))
        with self.assertRaises(TooMuch):
            image_content(chart(内容=[{"标题": "a", "数值": 1e-300}, {"标题": "b", "数值": 1}]), 0)


class SlidesTest(unittest.TestCase):
    def test_file(self):
        content = slides_content(deck(标题='A&B <"改版">'), 0)
        data = render_slides(content, "由 AI 同事小同整理")
        self.assertEqual(data, render_slides(content, "由 AI 同事小同整理"))  # 批准后靠这一点核对
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            for name in names:
                ElementTree.fromstring(archive.read(name))
            types = ElementTree.fromstring(archive.read("[Content_Types].xml"))
            for part in types.iter("{http://schemas.openxmlformats.org/package/2006/content-types}Override"):
                self.assertIn(part.get("PartName")[1:], names)
            for name in (n for n in names if n.endswith(".rels")):  # 引用的部件都在，也没有外链
                base = Path(name).parent.parent
                for rel in ElementTree.fromstring(archive.read(name)):
                    self.assertIsNone(rel.get("TargetMode"))
                    self.assertIn(os.path.normpath(base / rel.get("Target")), names)
        cover, *pages = texts(data)
        self.assertEqual(cover[:2], ['A&B <"改版">', "给周会用"])
        self.assertEqual(len(pages), 3)
        shown = "\n".join(outline(SLIDES, content))
        for page in pages:  # 卡片上的全文和文件里的字一样
            for text in page[:-2]:
                self.assertIn(text, shown)
            self.assertEqual(page[-2], "由 AI 同事小同整理")

    def test_every_text_names_its_font(self):
        """不写明的由打开它的软件自己挑，标题和正文会不一样。"""
        with zipfile.ZipFile(io.BytesIO(render_slides(slides_content(deck(), 0), "x"))) as archive:
            for name in archive.namelist():
                if name.startswith("ppt/slides/slide"):
                    for run in ElementTree.fromstring(archive.read(name)).iter(A + "rPr"):
                        self.assertEqual((run.find(A + "latin").get("typeface"), run.find(A + "ea").get("typeface")),
                                         ("Arial", "Microsoft YaHei"))

    def test_table_that_cannot_fit(self):
        full = {"版式": "表格", "标题": "满", "表头": ["列" * 30] * 5, "行": [["格" * 30] * 5] * 7, "依据": []}
        with self.assertRaises(TooMuch):
            render_slides(slides_content(deck(页=[full]), 0), "x")


@unittest.skipUnless(infographic.image_available(), "没有安装 Pillow 或中文字体")
class ImageTest(unittest.TestCase):
    def draw(self, plan):
        from PIL import Image

        content = image_content(plan, 0)
        data = infographic.render_image(content, "由 AI 同事小同整理")
        self.assertEqual(data, infographic.render_image(content, "由 AI 同事小同整理"))
        return Image.open(io.BytesIO(data))

    def test_layouts(self):
        for plan in (steps(), steps("要点"), chart()):
            image = self.draw(plan)
            self.assertEqual((image.format, image.width), ("PNG", infographic.WIDTH))
        filled = steps(内容=[{"标题": "题" * 14, "说明": "满" * 50}] * 6, 标题="长" * 30)
        self.assertGreater(self.draw(filled).height, self.draw(steps()).height)

    def test_bars_remark(self):
        plan = chart(备注="四组没统计")
        self.assertIn("备注：四组没统计", outline(IMAGE, image_content(plan, 0)))
        self.assertGreater(self.draw(plan).size[1], self.draw(chart()).size[1])
        self.assertEqual(unsaid_numbers(IMAGE, image_content(chart(备注="另有 9 单"), 0), ["42 17.5"]), ["9"])

    def test_bars_in_proportion(self):
        image = self.draw(chart(内容=[{"标题": "甲", "数值": 100}, {"标题": "乙", "数值": 50}, {"标题": "丙", "数值": 0}]))
        rows = [sum(image.getpixel((x, y)) == (0x25, 0x63, 0xEB) for x in range(image.width)) for y in range(image.height)]
        long, short = max(rows), sorted({n for n in rows if n > 300})[0]
        self.assertAlmostEqual(short / long, 0.5, delta=0.02)

    def test_missing_glyph(self):
        with self.assertRaises(infographic.CannotDraw):
            self.draw(steps(标题="字体没有的字 \u1abe\U0001b170"))

    def test_font_setting(self):
        with mock.patch.dict(os.environ, {infographic.FONT_ENV: "/nowhere.ttf"}):
            self.assertIn(infographic.FONT_ENV, infographic.missing())


class GrantTest(unittest.TestCase):
    def test_separate_grant(self):
        granted = profile(make_groups=["g1"])
        self.assertTrue(authorize_making(Onboarding(granted, status=ACTIVE), "g1").requires_approval)
        self.assertFalse(authorize_making(Onboarding(granted, status=ACTIVE), "g2").allowed)
        self.assertFalse(authorize_making(Onboarding(granted), "g1").allowed)
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(granted.to_dict()))), granted)
        self.assertIn("做 PPT 和信息图", "\n".join(_profile_lines(granted)))
        self.assertNotIn("make_groups", profile().to_dict())  # 升级前发出的入职卡片不作废

    def test_rules(self):
        for group, extra in (("g-read", {}), ("g-out", {}),
                             ("g1", {"sensitive_groups": ["g1"], "allow_sensitive_model": True})):
            with self.subTest(group), self.assertRaises(ValueError):
                profile(make_groups=[group], **extra)


class UploadTest(unittest.TestCase):
    def test_multipart(self):
        seen = {}

        class Opener:
            def open(self, request, timeout):
                seen.update(body=request.data, type=request.get_header("Content-type"))
                return io.BytesIO(b'{"code": 0}')

        with mock.patch.object(feishu, "build_opener", Opener):
            feishu.urllib_upload("https://x.example.com", {}, {"file_type": "ppt"}, "file", 'a"\r\nb.pptx', b"\x00\r\n1")
        boundary = seen["type"].partition("boundary=")[2].encode()
        first, second = seen["body"].split(b"--" + boundary)[1:3]
        self.assertTrue(first.endswith(b'name="file_type"\r\n\r\nppt\r\n'))
        self.assertIn('filename="a___b.pptx"', second.decode("latin-1"))
        self.assertTrue(second.endswith(b"\r\n\r\n\x00\r\n1\r\n"))
        self.assertTrue(seen["body"].endswith(b"--" + boundary + b"--\r\n"))

    def test_longer_answer_only_when_asked(self):
        raw = json.dumps({"choices": [{"message": {"content": "字" * 3000}, "finish_reason": "stop"}]}).encode()
        with self.assertRaises(ModelError):
            ModelClient._parse(raw)
        self.assertEqual(len(ModelClient._parse(raw, 8000).text), 3000)


ASK = "@_user_1 做 PPT：订单改版进展，联调完成 60%"


class EndToEndTest(TaskingEndToEnd):
    # 只借用准备工作，不重跑父类的用例
    locals().update({name: None for name in dir(TaskingEndToEnd) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.uploads, self.files, self.on_group_send, self.on_upload = [], [], lambda: None, lambda: None
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            if body and body.get("msg_type") in ("file", "image"):
                in_group = url.endswith("/reply")
                if in_group:
                    self.on_group_send()
                self.files.append((url.split("/")[-2] if in_group else body["receive_id"], body["msg_type"],
                                   json.loads(body["content"]), body.get("uuid")))
                return {"code": 0, "data": {}}
            return inner(method, url, headers, body)

        def upload(url, headers, fields, field, filename, data):
            self.on_upload()
            self.uploads.append((url.rpartition("/")[2], fields, filename, data))
            return {"code": 0, "data": {f"{field}_key": f"key{len(self.uploads)}"}}

        for name, fake in (("urllib_transport", transport), ("urllib_upload", upload)):
            patcher = mock.patch.object(feishu, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.init(*MODEL, "--make-groups", "g1", "--force")

    def model(self, *answers):
        return super().model(*(a if isinstance(a, str) else json.dumps(a, ensure_ascii=False) for a in answers))

    def ask(self, post, said=ASK, **kwargs):
        super().ask(post, said, **kwargs)

    def works(self):
        return self.store.works.list()

    def in_group(self):
        return [f for f in self.files if f[0] == "om_q"]

    def test_seen_then_approved_then_sent_once(self):
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.say(post, "接口文档已经交了", message_id="om_1", mention="ou_x")
            self.ask(post)
            self.ask(post)  # 平台重复推送
            self.assertEqual([f[0] for f in self.files], ["ou_wang"])  # 批准前只有上级看得到
            card, = self.cards()
            shown = json.dumps(card, ensure_ascii=False)
            for part in ("联调完成 60%", "事项 | 负责人", "订单改版进展.pptx", "没有写明依据"):
                self.assertIn(part, shown)
            self.assertNotIn("没有找到，请仔细核对", shown)  # 60 在要求里说过
            approve = self.buttons(card)[0]
            post("", payload=self.click(approve, open_id="ou_a"))  # 不是直属上级
            self.assertEqual(self.in_group(), [])
            self.decide(post, card)
            post("", payload=self.click(approve))
        self.assertEqual(len(self.in_group()), 1)
        (path, fields, name, seen), (_, _, _, sent) = self.uploads
        self.assertEqual((path, fields["file_type"], name), ("files", "ppt", "订单改版进展.pptx"))
        self.assertEqual(seen, sent)  # 发出的就是看过的那份
        self.assertIn("联调完成 60%", texts(sent)[1])
        item, = self.works()
        self.assertEqual((item["status"], item["content"], item["request"]), ("done", {}, ""))
        self.assertIn("发到群里了", self.private("ou_a")[-1])
        self.assertEqual((self.replies, self.store.drafts.list()), ([], []))
        sent_to_model = self.calls[0][2].decode()
        self.assertIn("接口文档已经交了", sent_to_model)
        log = (self.dir / "audit.jsonl").read_text(encoding="utf-8")
        for action in ("work.propose", "work.approve", "work.send"):
            self.assertIn(action, log)
        self.assertNotIn("订单改版", log)

    def test_rejected(self):
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.decide(post, self.cards()[-1], 1)
        self.assertEqual((self.in_group(), self.works()[0]["status"], self.works()[0]["content"]), ([], "rejected", {}))
        self.assertIn("没有获批", self.private("ou_a")[-1])

    def test_unsaid_numbers_and_sources_on_card(self):
        plan = deck()
        plan["页"][0]["依据"] = [1]
        with self.model(plan), self.running_server("--auto-draft") as post:
            self.say(post, "接口文档已经交了", message_id="om_1", mention="ou_x")
            self.ask(post, "@_user_1 做 PPT：订单改版进展")
        shown = json.dumps(self.cards()[-1], ensure_ascii=False)
        self.assertIn("没有找到，请仔细核对：60", shown)
        self.assertRegex(shown, "第 2 页依据：赵一 .*「接口文档已经交了」")

    def test_not_granted_is_a_plain_question(self):
        self.init(*MODEL, "--force")
        with self.model("我不能做 PPT"), self.running_server("--auto-draft") as post:
            self.ask(post)
        self.assertEqual((self.works(), self.uploads, len(self.store.drafts.list())), ([], [], 1))

    def test_failures_told_to_requester(self):
        with self.model({"操作": "不做", "原因": "没有内容"}, "不是 JSON", "不是 JSON", deck(标题="长" * 31), deck(标题="长" * 31)), \
                self.running_server("--auto-draft") as post:
            for number, told in enumerate(("没有找到可以写进去的内容", "整理时出错", "超过 30 字")):
                self.ask(post, message_id=f"om_{number}")
                self.wait_for(lambda: any(told in text for text in self.private("ou_a")))
        self.assertEqual((self.works(), self.uploads), ([], []))

    def test_too_long_is_rewritten_once(self):
        with self.model(deck(标题="长" * 31), deck()), self.running_server("--auto-draft") as post:
            self.ask(post)
        self.assertEqual(len(self.cards()), 1)
        first, second = (json.loads(json.loads(call[2])["messages"][1]["content"]) for call in self.calls)
        self.assertNotIn("要改的地方", first)
        self.assertIn("长" * 31, second["要改的地方"])
        self.assertIn("长" * 31, second["上次的输出"])
        self.assertEqual(second["要求"], first["要求"])

    def test_too_many_pages_is_not_rewritten(self):
        with self.model(deck(页=deck()["页"] * 4), deck()), self.running_server("--auto-draft") as post:
            self.ask(post)  # 改写就得丢内容，由提出人决定要哪些
            self.wait_for(lambda: self.private("ou_a"))
        self.assertIn("超过 10 个", self.private("ou_a")[-1])
        self.assertEqual(len(self.calls), 1)

    def test_own_reply_is_material(self):
        """先整理出会议结论，再回复那条说「做成 PPT」。"""
        drafts = self.store.drafts
        for group, answer_to, text in (("g1", "", "会上定了：一月先上线搜索"), ("g2", "", "别的群的回复"), ("g1", "ou_x", "私聊给本人的")):
            draft = drafts.add(text, group, created_by="小同", **({"answer_to": answer_to} if answer_to else {}))
            drafts.approve(draft["id"], "王经理")
            drafts.mark_sent(draft["id"], "小同", message_id=f"om_{group}{answer_to}")
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 做成 PPT", reply_to="om_g1")
        material = json.loads(json.loads(self.calls[0][2])["messages"][1]["content"])
        said, = material["群消息"]
        self.assertEqual((said["内容"], material["所回复的消息"]), ("会上定了：一月先上线搜索", said["编号"]))
        self.assertIn("AI 同事", said["发言人"])

    def test_minutes_link_is_explained(self):
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 做 PPT：https://example.feishu.cn/" + "minutes/" + "a" * 24)
            self.wait_for(lambda: self.private("ou_a"))
        self.assertIn("不会打开妙记", self.private("ou_a")[-1])
        self.assertEqual(self.calls, [])

    def test_no_drawing_component(self):
        with mock.patch.object(making, "missing", lambda: "安装 requirements-images.txt"), \
                self.model(chart()), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 做信息图：各组工单")
            self.wait_for(lambda: self.private("ou_a"))
        self.assertIn("还没装好画图要用的组件", self.private("ou_a")[-1])
        self.assertEqual(self.calls, [])  # 没有白调模型

    @unittest.skipUnless(infographic.image_available(), "没有安装 Pillow 或中文字体")
    def test_image(self):
        with self.model(chart()), self.running_server("--auto-draft") as post:
            self.ask(post, "@_user_1 做信息图：一组 42 单，二组 17.5 单")
            self.decide(post, self.cards()[-1])
        self.assertEqual([u[:3] for u in self.uploads], [("images", {"image_type": "message"}, "各组本周工单.png")] * 2)
        self.assertEqual(self.in_group()[0][1:3], ("image", {"image_key": "key2"}))

    def test_changed_program_is_not_sent(self):
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post)
            with mock.patch.object(making, "render_slides", lambda *args: b"new"):
                self.decide(post, self.cards()[-1])
        self.assertEqual((self.in_group(), self.works()[0]["status"]), ([], "failed"))
        self.assertIn("和送审时的不一样", self.private("ou_a")[-1])

    def test_send_errors(self):
        def fail(*errors):
            left = list(errors)

            def step():
                if left and (error := left.pop(0)):
                    raise error
            return step

        unsure, refused = feishu.FeishuError("超时"), feishu.FeishuError("x", 230002)
        for errors, status, times in (((unsure,), "done", 1), ((unsure, unsure), "unknown", 0), ((refused,), "failed", 0),
                                      ((unsure, refused), "unknown", 0)):
            with self.subTest(errors):
                self.init(*MODEL, "--make-groups", "g1", "--force")
                self.files.clear()
                (self.dir / "works.json").unlink(missing_ok=True)
                (self.dir / "jobs.json").unlink(missing_ok=True)
                self.on_group_send = fail(*errors)
                with self.model(deck()), self.running_server("--auto-draft") as post:
                    self.ask(post)
                    self.decide(post, self.cards()[-1])
                self.assertEqual((self.works()[0]["status"], len(self.in_group())), (status, times))

    def test_grant_withdrawn_before_approval(self):
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post)
        self.init(*MODEL, "--force")
        with self.assertRaises(ValueError):
            self.store.approvals.create_work(self.works()[0]["id"], "x")

    def test_handover_keeps_unless_given(self):
        self.run_cli("handover", "--make-groups", "", "--actor", "管理员")
        self.assertEqual(self.store.coworker.load().profile.make_groups, [])

    def test_file_not_delivered_means_no_card(self):
        def broken():
            raise feishu.FeishuError("x", 99991672)

        self.on_upload = broken
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post)
            self.wait_for(lambda: self.private("ou_a"))
        self.assertEqual(self.cards(), [])
        self.assertIn("没能发给负责人过目", self.private("ou_a")[-1])

    def test_recalled(self):
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post)
            post("", payload={"header": {"event_type": "im.message.recalled_v1", "token": "verify-me"},
                              "event": {"message_id": "om_q", "chat_id": "g1", "recall_time": str(int(time.time() * 1000))}})
            self.wait_for(lambda: self.works()[0]["status"] == "rejected")
        self.assertEqual(self.in_group(), [])

    def test_recover_and_expire(self):
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post)
        store, item_id = self.store.works, self.works()[0]["id"]
        store.decide(item_id, True, "王经理")
        store.begin(item_id)
        with self.running_server("--auto-draft"):
            self.wait_for(lambda: self.works()[0]["status"] == "unknown")
        self.assertIn("可能发出了", self.private("ou_a")[-1])
        store.add({**{key: "" for key in ("message_id", "group_id", "requester_open_id", "requester", "kind", "title",
                                          "request", "footer", "filename", "sha256")},
                   "message_id": "om_z", "requester": "赵一", "content": {"x": 1}, "notes": [], "sources": []})
        store._clock = lambda: time.time() + 25 * 3600
        store.purge()
        self.assertEqual((self.works()[-1]["status"], self.works()[-1]["content"]), ("expired", {}))
        store._clock = time.time

    def test_backstage(self):
        with self.model(deck()), self.running_server("--auto-draft") as post:
            self.ask(post)
        view = View(self.store)
        self.assertTrue(any("做 PPT：订单改版进展" in w.title for w in view.waiting()))
        activity, = view.activities(1)
        self.assertEqual((activity.kind, activity.status), (WORK, "等上级批准"))


if __name__ == "__main__":
    unittest.main()
