"""群文件和图片：授权与隔离、解析、坏文件不拖垮服务、随提问发给模型。飞书与模型均为本地模拟。"""
import contextlib
import io
import json
import os
import sys
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import quoteattr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import try_files  # noqa: E402
from file_samples import docx, paragraphs, pdf, png, rows, xlsx, zipped  # noqa: E402
from open_ai_coworker import ModelClient, ModelConfigError, feishu, file_reader, file_text  # noqa: E402
from open_ai_coworker.approvals import _profile_lines  # noqa: E402
from open_ai_coworker.file_reader import FileReader, image_type, summarize_files  # noqa: E402
from open_ai_coworker.file_text import Unreadable, parse  # noqa: E402
from open_ai_coworker.profile import CoworkerProfile  # noqa: E402
from test_autodraft import EndToEndTest as AutoDraftEndToEnd  # noqa: E402
from test_documents import GUIDE, MODEL, FakeFeishu, profile  # noqa: E402
from test_model import FakeServerCase, reply  # noqa: E402

PNG = png((255, 0, 0))


class ProfileTest(unittest.TestCase):
    def test_rules(self):
        saved = profile(file_groups=["g1"])
        self.assertEqual(CoworkerProfile.from_dict(json.loads(json.dumps(saved.to_dict()))), saved)
        self.assertNotIn("file_groups", profile().to_dict())  # 没授权的，旧入职卡片不作废
        for bad in ("g-out", "g-read", "g-unknown"):  # 外部群、没获准外发、不在白名单
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                profile(file_groups=[bad])

    def test_shown_on_onboarding_card(self):
        self.assertIn("图片原图发给上述模型服务", "\n".join(_profile_lines(profile(file_groups=["g1"]))))
        self.assertNotIn("图片", "\n".join(_profile_lines(profile())))


class ParseTest(unittest.TestCase):
    def fails(self, data, reason, call=parse):
        with self.assertRaises(Unreadable) as caught:
            call(data)
        self.assertIn(reason, str(caught.exception))

    def test_plain_text(self):
        for encoding in ("utf-8", "utf-8-sig", "gb18030", "utf-16"):
            with self.subTest(encoding=encoding):
                self.assertEqual(parse("姓名,城市\n李小明,杭州".encode(encoding)), ("姓名,城市\n李小明,杭州", ""))
        text, note = parse("长".encode() * 30000)
        self.assertEqual((len(text), note), (20000, "全文 30000 字，这里只有开头 20000 字"))
        for data in (b"\x00\x01\x02\x03" * 100, b"\xff\xfe\x00", b"GIF89a\x00\x00\x00"):
            self.fails(data, "不支持这种格式")
        self.fails(b"", "没有文字")

    def test_word(self):
        body = (paragraphs("退款说明") + "<w:tbl><w:tr><w:tc>" + paragraphs("天数") + "</w:tc><w:tc>"
                + paragraphs("比例") + "</w:tc></w:tr></w:tbl>"
                "<w:p><w:r><w:t>7 天</w:t><w:tab/><w:t>内</w:t></w:r><w:del><w:r><w:delText>不</w:delText></w:r></w:del>"
                "<w:ins><w:r><w:t>可退</w:t></w:r></w:ins></w:p>")
        self.assertEqual(parse(docx(body)), ("退款说明\n天数 | 比例\n7 天\t内可退", ""))
        self.assertEqual(parse(docx(body, **{"word/media/image1.png": PNG}))[1], "文档里的图片没有读")
        text, note = parse(docx(paragraphs(*["一段话" * 100] * 100)))
        self.assertLessEqual(len(text), 20000)
        self.assertIn("只有开头一部分", note)

    def test_word_footnotes_and_omissions(self):
        body = ('<w:p><w:pPr><w:numPr/></w:pPr><w:r><w:t>可以退款</w:t></w:r><w:r><w:footnoteReference w:id="2"/></w:r>'
                "<w:r><w:t>。</w:t></w:r></w:p>")
        word = 'xmlns:w="urn:w"'
        text, note = parse(docx(body, **{
            "word/footnotes.xml": f'<w:footnotes {word}><w:footnote w:id="0"/><w:footnote w:id="2">'
                                  + paragraphs("打折商品除外") + "</w:footnote></w:footnotes>",
            "word/header1.xml": f"<w:hdr {word}>" + paragraphs("内部资料") + "</w:hdr>",
            "word/footer1.xml": f"<w:ftr {word}>" + paragraphs("1") + "</w:ftr>",
            "word/comments.xml": f"<w:comments {word}><w:comment>" + paragraphs("待定") + "</w:comment></w:comments>"}))
        self.assertEqual(text, "可以退款［脚注：打折商品除外］。")
        self.assertEqual(note, "页眉页脚没有读；批注没有读；自动编号（如「第三条」「1.」）没有读出来")
        page_number = f"<w:ftr {word}>" + paragraphs("- 1 -") + "</w:ftr>"
        self.assertEqual(parse(docx(paragraphs("甲"), **{"word/footer1.xml": page_number}))[1], "")

    def test_excel(self):
        styles = ('<numFmts><numFmt numFmtId="164" formatCode="yyyy&quot;年&quot;m"/>'
                  '<numFmt numFmtId="165" formatCode="0.0&quot;days&quot;"/></numFmts>'
                  '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/><xf numFmtId="165"/></cellXfs>')
        first = ('<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="b"><v>1</v></c></row><row r="2"/>'
                 '<row r="5"><c r="A5" s="1"><v>46038</v></c><c r="B5" s="2"><v>46038.5</v></c>'
                 '<c r="C5" s="3"><v>0.30000000000000004</v></c><c r="D5"><v>12345678901234567890</v></c>'
                 '<c r="E5"><f>A1</f></c><c r="F5" t="str"><f>A1</f><v>甲</v></c></row>')
        text, note = parse(xlsx({"需求": first, "备注": rows(["内部"])}, ["名称"], styles, "hidden"))
        self.assertEqual((text.splitlines(), note), ([
            "工作表「需求」：", "第 1 行 A=名称；C=是",
            "第 5 行 A=2026-01-16；B=2026-01-16 12:00；C=0.3；D=12345678901234567890；"
            "E=（公式，文件里没有存结果）；F=甲",
            "工作表「备注」（隐藏的工作表）：", "第 1 行 A=内部"], ""))
        self.fails(xlsx({"空": ""}), "没有文字")

    def test_excel_number_formats(self):
        """日期、时间、时长、百分比都存成普通数字，只有格式能区分，弄错会改变意思。"""
        for code, value, expected in (
            (9, "0.25", "25%"), ("0.0%;[Red]-0.0%", "-0.07", "-7%"), (0, "0.25", "0.25"),
            ('0"%"', "25", "25"), (46, "1.5", "36:00:00"), ("[h]:mm", "1.5", "36:00:00"),
            ("[mm]:ss", "0.0625", "1:30:00"), ("[Red]0.0", "1.5", "1.5"), (20, "0.375", "09:00"),
            ("h:mm", "1.5", "12:00"), (21, "0.5001", "12:00:09"), (14, "46038", "2026-01-16"),
            ('m"月"d"日"', "46038", "2026-01-16"), ("[$-804]yyyy/m/d h:mm", "46038.5", "2026-01-16 12:00"),
            (14, "-1", "-1"), ("General", "46038", "46038"), (14, "1e300", "1e300"),
        ):
            custom = isinstance(code, str)
            styles = (f"<numFmts><numFmt numFmtId=\"164\" formatCode={quoteattr(code)}/></numFmts>" if custom else "") \
                + f'<cellXfs><xf numFmtId="0"/><xf numFmtId="{164 if custom else code}"/></cellXfs>'
            data = f'<row r="1"><c r="A1" s="1"><v>{value}</v></c></row>'
            with self.subTest(code=code, value=value):
                self.assertTrue(parse(xlsx({"表": data}, styles=styles))[0].endswith(f"A={expected}"))

    def test_long_excel_is_cut_between_rows(self):
        line = ["登录改版" * 5]
        text, note = parse(xlsx({"一": rows(*[line] * 2000), "二": rows(line)}))
        self.assertTrue(text.endswith(line[0]))
        self.assertEqual(note, "内容太长，工作表「一」只有开头一部分，「二」 没有读")

    def test_unreadable_formats(self):
        old = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        for data, reason in (
            (old + b"\0" * 100, "旧版 Office"), (old + "EncryptedPackage".encode("utf-16-le"), "加了密码"),
            (zipped({"ppt/presentation.xml": "<a/>"}), "不支持这种格式"),
            (zipped({"word/document.xml": "<!DOCTYPE a [<!ENTITY b 'c'>]><a>&b;</a>"}), "已损坏"),
        ):
            with self.subTest(reason=reason):
                self.fails(data, reason)
        encrypted = bytearray(docx(paragraphs("密")))
        encrypted[encrypted.rindex(b"PK\x01\x02") + 8] |= 1
        self.fails(bytes(encrypted), "加了密码")

    def test_zip_bomb(self):
        with mock.patch.object(file_text, "MAX_XML_BYTES", 1000):
            self.fails(docx(paragraphs("零" * 5000)), "解压后太大")
        with mock.patch.object(file_text, "MAX_ZIP_ENTRIES", 2):
            self.fails(docx("", a="", b=""), "解压后太大")

    def test_child_process(self):
        """坏文件、超时和内存用尽只影响这一次读取；子进程拿不到密钥。"""
        self.assertEqual(file_text.extract(docx(paragraphs("你好 😀"))), ("你好 😀", ""))
        self.fails(docx(paragraphs("你好"))[:-30], "已损坏", file_text.extract)
        self.fails(docx("<w:p>" * 50000), "已损坏", file_text.extract)
        bomb = docx("<w:p/>" * 6_000_000)  # 解压后 36 MB
        started = time.monotonic()
        self.fails(bomb, "解压后太大", file_text.extract)
        self.assertLess(time.monotonic() - started, 20)
        self.fails(b"x", "已损坏", lambda data: file_text.extract(data, timeout=0.001))
        done = mock.Mock(stdout=b'{"text": "a", "note": ""}')
        with mock.patch.dict(os.environ, {"FEISHU_APP_SECRET": "fake", "COWORKER_MODEL_API_KEY": "fake"}), \
                mock.patch.object(file_text.subprocess, "run", return_value=done) as run:
            file_text.extract(b"x")
        self.assertNotIn("fake", str(run.call_args.kwargs["env"]))

    def test_pdf_component_missing(self):
        with mock.patch.object(file_text, "pdf_available", return_value=False):
            self.fails(pdf("hello"), "没有安装读 PDF 的组件")

    @unittest.skipUnless(file_text.pdf_available(), "没有安装 pypdf")
    def test_pdf(self):
        self.assertEqual(file_text.extract(pdf("Refund within 7 days", "", "Contact support")), (
            "第 1 页：\nRefund within 7 days\n第 3 页：\nContact support", "第 2 页没有文字，可能是图片，没有读到"))
        self.fails(pdf(""), "可能是扫描件", file_text.extract)
        self.fails(b"%PDF-1.4\n" + b"\x00" * 1000, "已损坏", file_text.extract)
        with mock.patch.object(file_text, "MAX_PDF_PAGES", 1):
            self.assertEqual(parse(pdf("a", "b"))[1], "共 2 页，这里只有前 1 页")
        import pypdf
        for password, reason in (("secret", "加了密码"), ("", None)):
            writer, out = pypdf.PdfWriter(io.BytesIO(pdf("Refund"))), io.BytesIO()
            writer.encrypt(password, "owner", algorithm="RC4-128")
            writer.write(out)
            if reason:
                self.fails(out.getvalue(), reason, file_text.extract)
            else:  # 只限制打印、没设打开密码的能读
                self.assertIn("Refund", file_text.extract(out.getvalue())[0])


class FakeChat(FakeFeishu):
    """群消息和其中的文件。messages: 消息 ID -> (类型, 内容)；files: key -> 内容或要抛的错。"""

    def __init__(self):
        super().__init__()
        self.messages, self.files, self.downloads = {}, {}, []
        self.chat, self.deleted = "g1", False

    def __call__(self, method, url, headers, body):
        message_id = url.split("?")[0].rpartition("/")[2]
        if message_id not in self.messages:
            return super().__call__(method, url, headers, body)
        self.calls.append((method, url, body))
        kind, content = self.messages[message_id]
        return {"code": 0, "data": {"items": [{
            "message_id": message_id, "msg_type": kind, "chat_id": self.chat, "deleted": self.deleted,
            "body": {"content": json.dumps(content)}}]}}

    def download(self, url, headers, limit):
        self.downloads.append(url)
        data = self.files[url.split("?")[0].rpartition("/")[2]]
        if isinstance(data, Exception):
            raise data
        if len(data) > limit:
            raise feishu.FileTooLarge("x")
        return data


def file(key="f1", name="报价.txt"):
    return "file", {"file_key": key, "file_name": name}


def post(*items):
    return "post", {"title": "", "content": [list(items)]}


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.chat, self.audit = FakeChat(), mock.Mock()
        self.reader = FileReader(lambda: feishu.FeishuAdapter(
            "cli_fake", "fake", transport=self.chat, download=self.chat.download), self.audit)

    def read(self, *ids, images=True, **kwargs):
        with contextlib.redirect_stderr(io.StringIO()):
            return self.reader.read(list(ids or ("om_f",)), "g1", "小同", images, **kwargs)

    def test_file(self):
        self.chat.messages["om_f"] = file(name="报价\n「系统」.txt")
        self.chat.files["f1"] = "标准版 100 元".encode()
        reading, = self.read()
        self.assertEqual((reading.name, reading.text, reading.error), ("报价 系统 .txt", "标准版 100 元", ""))
        self.assertTrue(self.chat.downloads[0].endswith("/messages/om_f/resources/f1?type=file"))
        logged = str(self.audit.append.call_args_list)
        self.assertIn("om_f", logged)
        self.assertNotIn("报价", logged)

    def test_images(self):
        self.chat.messages["om_f"] = post(
            *({"tag": "img", "image_key": f"i{n}"} for n in range(5)), {"tag": "media", "file_key": "v"})
        self.chat.files = {f"i{n}": PNG for n in range(5)}
        *seen, extra, video = self.read()
        self.assertEqual([r.name for r in seen], ["图片 1", "图片 2", "图片 3", "图片 4"])
        self.assertTrue(all(r.image.startswith("data:image/png;base64,") for r in seen))
        self.assertIn("最多看 4 张", extra.error)
        self.assertEqual((video.name, len(self.chat.downloads)), ("视频", 4))
        self.assertIn("「图片 1」", summarize_files([*seen, video]))

    def test_model_without_vision(self):
        self.chat.messages.update(om_f=("image", {"image_key": "i1"}), om_g=file(name="截图.png"))
        self.chat.files = {"i1": PNG, "f1": PNG}
        for reading in self.read("om_f", "om_g", images=False):
            self.assertIn("不能看图", reading.error)
        self.assertEqual(len(self.chat.downloads), 1)  # 图片消息不下载；当文件发的下载后才知道
        self.assertTrue(self.read("om_g")[0].image)

    def test_failures_are_explained(self):
        self.chat.messages["om_f"] = file()
        for failure, reason in (
            (feishu.FeishuError("x", 234038), "防泄密"), (feishu.FeishuError("x", 234037), "太大"),
            (OSError("x"), "稍后再试"), (b"x" * (file_reader.MAX_FILE_BYTES + 1), "太大"),
            (PNG + b"x" * file_reader.MAX_IMAGE_BYTES, "太大"),
        ):
            self.chat.files["f1"] = failure
            reading, = self.read()
            self.assertIn(reason, reading.error)
        self.chat.messages["om_f"] = ("image", {"image_key": "f1"})
        self.chat.files["f1"] = b"BM not supported"
        self.assertIn("不支持这种图片格式", self.read()[0].error)

    def test_messages_without_readable_files(self):
        for kind, name in (("audio", "语音"), ("merge_forward", "合并转发的消息")):
            self.chat.messages["om_f"] = (kind, {})
            self.assertEqual(self.read()[0].name, name)
        self.chat.messages["om_f"] = ("text", {"text": "好的"})
        self.assertEqual(self.read(), [])
        self.assertEqual(self.chat.downloads, [])

    def test_other_group_and_withdrawn_message(self):
        self.chat.messages["om_f"], self.chat.files["f1"] = file(), b"secret"
        self.chat.chat = "g2"
        self.assertTrue(self.read()[0].error)
        self.chat.chat, self.chat.deleted = "g1", True
        self.assertIn("已撤回", self.read()[0].error)
        self.assertEqual(self.chat.downloads, [])

    def test_grant_withdrawn_between_requests(self):
        self.chat.messages["om_f"], self.chat.files["f1"] = file(), b"secret"
        stopped = ValueError("已停用")
        for passed, downloads in ((1, 0), (2, 1)):
            self.chat.downloads.clear()
            with self.assertRaisesRegex(ValueError, "已停用"):
                self.read(check=mock.Mock(side_effect=[None] * passed + [stopped] * 2))
            self.assertEqual(len(self.chat.downloads), downloads)

    def test_image_types(self):
        for data, kind in ((PNG, "image/png"), (b"\xff\xd8\xff\xe0", "image/jpeg"),
                           (b"RIFF\0\0\0\0WEBPVP8", "image/webp"), (b"<svg/>", "")):
            self.assertEqual(image_type(data), kind)


class DownloadTest(unittest.TestCase):
    def fetch(self, limit=100, **response):
        with mock.patch.object(feishu, "build_opener") as opener:
            opener.return_value.open.configure_mock(**response)
            return feishu.urllib_download("https://x/y?z=1", {}, limit)

    def body(self, *chunks, length=0):
        response = mock.MagicMock(length=length)
        response.__enter__.return_value = response
        response.read1.side_effect = [*chunks, b""]
        return response

    def test_limits(self):
        self.assertEqual(self.fetch(return_value=self.body(b"ab", b"c")), b"abc")
        endless = self.body(*[b"x" * 60] * 100)
        with self.assertRaises(feishu.FileTooLarge):
            self.fetch(return_value=endless)
        self.assertEqual(endless.read1.call_count, 2)  # 超过就停，不下完
        with self.assertRaisesRegex(feishu.FeishuError, "没有下载完整"):
            self.fetch(return_value=self.body(b"ab", length=5))
        with mock.patch.object(feishu, "DOWNLOAD_SECONDS", -1), \
                self.assertRaisesRegex(feishu.FeishuError, "超时"):
            self.fetch(return_value=self.body(b"ab"))

    def test_error_code(self):
        error = urllib.error.HTTPError("https://x", 400, "", {}, io.BytesIO(b'{"code": 234038, "msg": "m"}'))
        with self.assertRaises(feishu.FeishuError) as caught:
            self.fetch(side_effect=error)
        self.assertEqual(caught.exception.code, 234038)


class ModelImagesTest(unittest.TestCase):
    def test_from_env(self):
        env = {"COWORKER_MODEL_BASE_URL": "https://m.example.com/v1"}
        for value, expected in ((None, False), ("off", False), ("on", True), (" ON ", True)):
            extra = {} if value is None else {"COWORKER_MODEL_IMAGES": value}
            self.assertEqual(ModelClient.from_env("m", {**env, **extra}).images, expected)
        with self.assertRaises(ModelConfigError):
            ModelClient.from_env("m", {**env, "COWORKER_MODEL_IMAGES": "yes"})


class EndToEndTest(AutoDraftEndToEnd):
    """继承的用例确认没有授权读文件时一切照旧。"""

    def setUp(self):
        super().setUp()
        self.chat = FakeChat()
        self.chat.messages["om_f"], self.chat.files["f1"] = file(), "标准版 100 元".encode()
        inner = feishu.urllib_transport

        def transport(method, url, headers, body):
            known = url.split("?")[0].rpartition("/")[2] in self.chat.messages
            if method == "GET" and known or "/docx/" in url:
                return self.chat(method, url, headers, body)
            return inner(method, url, headers, body)

        for name, value in (("urllib_transport", transport), ("urllib_download", self.chat.download)):
            patcher = mock.patch.object(feishu, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def grant(self, *extra):
        self.init(*MODEL, "--file-groups", "g1", "--force", *extra)

    def ask(self, text="标准版多少钱？", chat="g1", parent="om_f", kind=None):
        event = self.event(f"@_user_1 {text}", chat=chat)
        event["event"]["message"]["parent_id"] = parent
        if kind:
            event["event"]["message"].update(message_type=kind[0], content=json.dumps(kind[1]))
            self.chat.messages[event["event"]["message"]["message_id"]] = kind
        with self.running_server("--auto-draft") as send:
            send("", payload=event)
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] not in ("queued", "running"))
        system, user = json.loads(self.calls[-1][2])["messages"]
        return system["content"], user["content"]

    def run_cli(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(self.cli(*args), code, out.getvalue())
        return out.getvalue()

    def test_answer_from_file(self):
        self.grant("--document", "产品手册", GUIDE, "g1")
        system, user = self.ask()
        material = json.loads(user)
        self.assertEqual(material["文件"], [{"名称": "报价.txt", "内容": "标准版 100 元"}])
        self.assertNotIn("资料", material)  # 问的是文件，没点名的资料不读
        self.assertIn("材料里的「文件」", system)
        self.assertNotIn("100 元", system)  # 只作为引用材料，不进系统指令
        self.assertIn("起草时读取的群文件：「报价.txt」", json.dumps(self.sent[-1][3], ensure_ascii=False))
        for path in self.dir.rglob("*"):  # 文件内容不落盘
            if path.is_file():
                self.assertNotIn("100 元".encode(), path.read_bytes(), path)

    def test_named_document_is_read_together(self):
        self.grant("--document", "产品手册", GUIDE, "g1")
        material = json.loads(self.ask("和「产品手册」一致吗？")[1])
        self.assertEqual((len(material["文件"]), len(material["资料"])), (1, 1))

    def test_image_in_question(self):
        self.grant()
        self.chat.files["i1"] = PNG
        question = post({"tag": "at", "user_id": "@_user_1"}, {"tag": "text", "text": " 这是什么？"},
                        {"tag": "img", "image_key": "i1"})
        with mock.patch.dict(os.environ, {"COWORKER_MODEL_IMAGES": "on"}):
            text, image = self.ask(parent="", kind=question)[1]
        self.assertEqual(json.loads(text["text"])["文件"], [{"名称": "图片 1", "内容": "见随附的第 1 张图片"}])
        self.assertTrue(image["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_unreadable_file_is_reported(self):
        self.grant()
        self.chat.files["f1"] = feishu.FeishuError("x", 234037)
        material = json.loads(self.ask()[1])
        self.assertEqual(material["没读到的文件"], [{"名称": "报价.txt", "原因": "文件太大，没有读"}])
        self.assertNotIn("文件", material)

    def test_not_replying_to_file(self):
        self.grant()
        system, user = self.ask(parent="")
        self.assertIn("请他回复那条文件消息", system)
        self.assertEqual((set(json.loads(user)), self.chat.calls), ({"近期消息", "要回复的问题"}, []))

    def test_group_without_grant(self):
        self.grant()
        system, user = self.ask(chat="g2")
        self.assertNotIn("文件消息", system)
        self.assertEqual((set(json.loads(user)), self.chat.calls), ({"近期消息", "要回复的问题"}, []))

    def test_suspended_while_downloading(self):
        self.grant()
        original = self.chat.download

        def suspend(*args):
            self.run_cli("onboard", "suspend", "--actor", "admin")
            return original(*args)

        event = self.event()
        event["event"]["message"]["parent_id"] = "om_f"
        with mock.patch.object(feishu, "urllib_download", suspend), \
                self.running_server("--auto-draft") as send:
            send("", payload=event)
            self.wait_for(lambda: self.jobs() and self.jobs()[0]["status"] == "skipped")
        self.assertEqual(self.calls, [])

    def test_revoked_grant_blocks_existing_draft(self):
        self.grant()
        self.ask()
        draft_id = self.store.drafts.list()[0]["id"]
        self.assertIn("可以读文件的群：g1 -> （无）", self.run_cli("handover", "--file-groups", ""))
        self.run_cli("onboard", "approve-supervisor", "--actor", "王经理")
        self.run_cli("onboard", "approve-department", "--actor", "部门负责人")
        self.assertIn("不能读该群的文件", self.run_cli(
            "draft", "approve", draft_id, "--by", "王经理", code=1))


class CasesTest(FakeServerCase):
    """虚构用例与试跑脚本。不评价模型答得好不好。"""

    def test_material_is_sent(self):
        cases = try_files.load_cases()
        self.assertEqual(len({case["id"] for case in cases}), len(cases))
        url, calls = self.serve(reply("好的"))
        for case in cases:
            with self.subTest(case=case["id"]):
                try_files.run_case(case, ModelClient(url, "m", images=True))
                content = json.loads(calls[-1][2])["messages"][1]["content"]
                has_image = "colors" in case["file"]
                self.assertEqual(isinstance(content, list), has_image)
                material = json.loads(content[0]["text"] if has_image else content)
                self.assertEqual(set(material) & {"文件", "没读到的文件"},
                                 {"没读到的文件" if "error" in case["file"] else "文件"})

    def test_report(self):
        url, _ = self.serve(reply("标准版 100 元，见报价.xlsx"))
        env = {"COWORKER_MODEL_BASE_URL": url, "COWORKER_MODEL_API_KEY": "fake-key"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            try_files.main(["--model", "m", "--repeat", "1"])
        self.assertIn("没有跑看图的用例", out.getvalue())
        self.assertNotIn("fake-key", out.getvalue())


if __name__ == "__main__":
    unittest.main()
