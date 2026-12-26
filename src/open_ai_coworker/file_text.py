"""把群文件的内容解析成文字：纯文本、PDF、Word（.docx）、Excel（.xlsx）。

文件谁都能发，可能是坏的，也可能是故意做来拖垮服务的，所以 extract() 在单独的子进程里解析：
限定内存和时间，到时就杀掉；子进程拿不到飞书和模型的密钥。内容从管道传入，不落盘。
只取文字，不运行宏和脚本，不打开链接。

子进程直接运行本文件，所以这里只能用标准库，不能相对导入。PDF 另需可选依赖 pypdf
（requirements-files.txt），没有安装时如实说明。
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from xml.etree import ElementTree

MAX_CHARS = 20000  # 一个文件最多取多少字
TIMEOUT_SECONDS = 30
MAX_MEMORY_BYTES = 1024 * 1024 * 1024
MAX_XML_BYTES = 30 * 1024 * 1024  # 压缩包里单个 XML 解压后的上限，防压缩炸弹
MAX_ZIP_ENTRIES = 5000
MAX_PDF_PAGES = 200

DAMAGED = "文件已损坏或内容太复杂，读不出来"
ENCRYPTED = "文件加了密码，读不了"
TOO_LARGE = "文件解压后太大，没有读"
UNSUPPORTED = "不支持这种格式，目前能读纯文本、PDF、Word（.docx）、Excel（.xlsx）和常见图片"
OLD_OFFICE = "不支持旧版 Office 格式，请另存为 .docx 或 .xlsx 再发"
NO_PDF = "这里没有安装读 PDF 的组件"


class Unreadable(ValueError):
    """读不了，说明可以直接告诉提问人。"""


class _Full(Exception):
    """取到的字数已够，不再往下读。"""


class _Output:
    """攒够 MAX_CHARS 就停，不把整个文件都解析完。"""

    def __init__(self):
        self.lines: list[str] = []
        self._left = MAX_CHARS

    def add(self, line: str) -> None:
        if len(line) + 1 > self._left:
            if not self.lines:  # 第一行就放不下，留开头，总比什么都没有好
                self.lines.append(line[:self._left])
            raise _Full
        self._left -= len(line) + 1
        self.lines.append(line)

    def text(self) -> str:
        return "\n".join(self.lines).strip()


# ---- 纯文本 ----

def _plain(data: bytes) -> tuple[str, str]:
    encodings = ("utf-16",) if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        # 二进制内容也可能碰巧能按 gb18030 解码
        if len(re.findall(r"[\x00-\x08\x0e-\x1f\x7f\ue000-\uf8ff]", text)) > len(text) / 100:
            break
        text = text.strip()
        return text[:MAX_CHARS], (
            f"全文 {len(text)} 字，这里只有开头 {MAX_CHARS} 字" if len(text) > MAX_CHARS else "")
    raise Unreadable(UNSUPPORTED)


# ---- Word 和 Excel：压缩包里的 XML ----

class _Builder(ElementTree.TreeBuilder):
    def doctype(self, *_) -> None:  # Office 文件里不会有；实体展开攻击要靠它
        raise Unreadable(DAMAGED)


def _xml(archive: zipfile.ZipFile, name: str) -> ElementTree.Element:
    with archive.open(name) as member:
        data = member.read(MAX_XML_BYTES + 1)  # 不信文件里写的大小
    if len(data) > MAX_XML_BYTES:
        raise Unreadable(TOO_LARGE)
    parser = ElementTree.XMLParser(target=_Builder())
    parser.feed(data)
    return parser.close()


def _tag(element: ElementTree.Element) -> str:
    return element.tag.rpartition("}")[2]


def _attr(element: ElementTree.Element, name: str) -> str:
    """不看命名空间：不同软件存出来的前缀和版本不一样。"""
    return next((v for k, v in element.attrib.items() if k.rpartition("}")[2] == name), "")


def _children(element: ElementTree.Element | None, tag: str) -> list[ElementTree.Element]:
    return [] if element is None else [child for child in element if _tag(child) == tag]


def _word_text(element: ElementTree.Element) -> str:
    """一段里的文字。修订中已删除的不算；兼容用的重复内容（Fallback）不取。"""
    parts = []
    for child in element:
        tag = _tag(child)
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "tab":
            parts.append("\t")
        elif tag in ("br", "cr"):
            parts.append("\n")
        elif tag == "p":  # 文本框里的段落
            parts.append("\n" + _word_text(child))
        elif tag not in ("Fallback", "del", "moveFrom", "pPr", "rPr"):
            parts.append(_word_text(child))
    return "".join(parts)


def _word_blocks(parent: ElementTree.Element, out: _Output) -> None:
    for child in parent:
        tag = _tag(child)
        if tag == "p":
            if text := _word_text(child).strip():
                out.add(text)
        elif tag == "tbl":
            for row in _children(child, "tr"):
                cells = [" ".join(_word_text(cell).split()) for cell in _children(row, "tc")]
                if any(cells):
                    out.add(" | ".join(cells))
        elif tag in ("sdt", "sdtContent", "ins", "customXml"):  # 目录、控件等的外壳
            _word_blocks(child, out)


def _put_footnotes(archive: zipfile.ZipFile, root: ElementTree.Element) -> None:
    """把脚注和尾注的内容放回正文里引用它的地方：限制条件常写在这里。"""
    for kind, label in (("footnote", "脚注"), ("endnote", "尾注")):
        references = [e for e in root.iter() if _tag(e) == f"{kind}Reference"]
        if not references:
            continue
        texts = {_attr(note, "id"): " ".join(_word_text(note).split())
                 for note in _xml(archive, f"word/{kind}s.xml")}
        for reference in references:
            reference.text = f"［{label}：{texts.get(_attr(reference, 'id')) or '没有读到'}］"
            reference.tag = "t"


def _word_omissions(archive: zipfile.ZipFile, root: ElementTree.Element) -> list[str]:
    """没有取出来的内容，逐样说明，免得读的人以为这就是全部。"""
    def has_text(prefix: str) -> bool:
        return any(re.search(r"[^\W\d]", _word_text(_xml(archive, name)))
                   for name in archive.namelist() if re.fullmatch(prefix + r"\d*\.xml", name))

    return [note for present, note in (
        (any(name.startswith("word/media/") for name in archive.namelist()), "文档里的图片没有读"),
        (has_text("word/(header|footer)"), "页眉页脚没有读"),
        (has_text("word/comments"), "批注没有读"),
        (any(_tag(e) == "numPr" for e in root.iter()), "自动编号（如「第三条」「1.」）没有读出来"),
    ) if present]


def _word(archive: zipfile.ZipFile) -> tuple[str, str]:
    root, out, notes = _xml(archive, "word/document.xml"), _Output(), []
    _put_footnotes(archive, root)
    try:
        for body in _children(root, "body"):
            _word_blocks(body, out)
    except _Full:
        notes.append("内容太长，这里只有开头一部分")
    notes += _word_omissions(archive, root)
    return out.text(), "；".join(notes)


# 内置格式的编号；自定义格式见 _style_of
_BUILTIN_STYLES = {
    **{str(number): "date" for number in (*range(14, 18), 22, *range(27, 37), *range(50, 59))},
    **{str(number): "time" for number in (18, 19, 20, 21, 45, 47)},
    "46": "duration", "9": "percent", "10": "percent",
}


def _style_of(code: str) -> str:
    """自定义格式是哪一类：percent、duration（如 [h]:mm）、date、time，或空串。"""
    code = re.sub(r'"[^"]*"|\\.', "", code).lower()
    elapsed = re.search(r"\[(h+|m+|s+)\]", code)
    code = re.sub(r"\[[^\]]*\]|general", "", code)
    if "%" in code:
        return "percent"
    if elapsed:
        return "duration"
    if re.search(r"[yd]", code) or "m" in code and not re.search(r"[hs]", code):
        return "date"
    return "time" if re.search(r"[hs]", code) else ""


def _styles(archive: zipfile.ZipFile) -> dict[int, str]:
    """单元格样式编号 -> 类别：日期、时长、百分比都存成普通数字，只有样式能区分。"""
    if "xl/styles.xml" not in archive.namelist():
        return {}
    root, known = _xml(archive, "xl/styles.xml"), dict(_BUILTIN_STYLES)
    for formats in _children(root, "numFmts"):
        for item in formats:
            known[_attr(item, "numFmtId")] = _style_of(_attr(item, "formatCode"))
    return {index: known[_attr(item, "numFmtId")] for formats in _children(root, "cellXfs")
            for index, item in enumerate(formats) if known.get(_attr(item, "numFmtId"))}


def _number(raw: str, style: str, epoch: datetime) -> str:
    try:
        value = float(raw)
    except ValueError:
        return raw
    if style == "percent":
        return f"{value * 100:.15g}%"
    if style == "duration":
        sign, seconds = "-" if value < 0 else "", round(abs(value) * 86400)
        return f"{sign}{seconds // 3600}:{seconds % 3600 // 60:02}:{seconds % 60:02}"
    if style and value >= 0:
        try:
            moment = epoch + timedelta(seconds=round(value * 86400))
        except OverflowError:
            return raw
        clock = f"{moment:%H:%M:%S}" if moment.second else f"{moment:%H:%M}"
        if style == "time" or value < 1:
            return clock
        return f"{moment:%Y-%m-%d}" + ("" if clock == "00:00" else f" {clock}")
    # 浮点误差（0.30000000000000004）不带进去；长整数（单号等）原样保留
    return raw if re.fullmatch(r"-?\d+", raw) else f"{value:.15g}"


def _string(item: ElementTree.Element) -> str:
    """字符串，可能拆成几截；注音不要。"""
    parts = [child.text or "" for child in item if _tag(child) == "t"]
    parts += [t.text or "" for run in _children(item, "r") for t in _children(run, "t")]
    return " ".join("".join(parts).split())


def _cell(cell: ElementTree.Element, shared: list[str], styles: dict[int, str], epoch: datetime) -> str:
    kind = _attr(cell, "t")
    if kind == "inlineStr":
        return "".join(_string(item) for item in _children(cell, "is"))
    raw = next((v.text or "" for v in _children(cell, "v")), "")
    if not raw:
        return "（公式，文件里没有存结果）" if _children(cell, "f") else ""
    if kind == "s":
        return shared[int(raw)]
    if kind == "b":
        return "是" if raw == "1" else "否"
    if kind in ("str", "e", "d"):
        return " ".join(raw.split())
    return _number(raw, styles.get(int(_attr(cell, "s") or 0), ""), epoch)


def _excel(archive: zipfile.ZipFile) -> tuple[str, str]:
    names, book = set(archive.namelist()), _xml(archive, "xl/workbook.xml")
    targets = {_attr(item, "Id"): _attr(item, "Target")
               for item in _xml(archive, "xl/_rels/workbook.xml.rels")}
    shared = [_string(item) for item in _xml(archive, "xl/sharedStrings.xml")] \
        if "xl/sharedStrings.xml" in names else []
    styles = _styles(archive)
    old_mac = any(_attr(item, "date1904") in ("1", "true") for item in _children(book, "workbookPr"))
    epoch = datetime(1904, 1, 1) if old_mac else datetime(1899, 12, 30)
    sheets = [sheet for group in _children(book, "sheets") for sheet in group]
    out, notes, done, empty = _Output(), [], [], True
    try:
        for sheet in sheets:
            name = _attr(sheet, "name")
            target = targets.get(_attr(sheet, "id"), "")
            path = target.lstrip("/") if target.startswith("/") else str(PurePosixPath("xl") / target)
            if path not in names:
                raise Unreadable(DAMAGED)
            hidden = "（隐藏的工作表）" if _attr(sheet, "state") in ("hidden", "veryHidden") else ""
            root = _xml(archive, path)
            out.add(f"工作表「{name}」{hidden}：")
            for data in _children(root, "sheetData"):
                for position, row in enumerate(_children(data, "row"), 1):
                    cells = []
                    for cell in _children(row, "c"):
                        column = re.match(r"[A-Z]*", _attr(cell, "r"))[0]
                        if text := _cell(cell, shared, styles, epoch):
                            cells.append(f"{column}={text}" if column else text)
                    if cells:
                        out.add(f"第 {_attr(row, 'r') or position} 行 " + "；".join(cells))
                        empty = False
            done.append(name)
    except _Full:
        rest = "、".join(f"「{_attr(s, 'name')}」" for s in sheets[len(done) + 1:])
        notes.append(f"内容太长，工作表「{name}」只有开头一部分"
                     + (f"，{rest} 没有读" if rest else ""))
        empty = False
    if any(name.startswith(("xl/media/", "xl/charts/")) for name in names):
        notes.append("表格里的图片和图表没有读")
    if any(re.match(r"xl/(comments|threadedComments)", name) for name in names):
        notes.append("单元格的批注没有读")
    return "" if empty else out.text(), "；".join(notes)


def _office(data: bytes) -> tuple[str, str]:
    archive = zipfile.ZipFile(io.BytesIO(data))
    entries = archive.infolist()
    names = {entry.filename for entry in entries}
    if len(entries) > MAX_ZIP_ENTRIES:
        raise Unreadable(TOO_LARGE)
    read = _word if "word/document.xml" in names else _excel if "xl/workbook.xml" in names else None
    if read is None:
        raise Unreadable(UNSUPPORTED)
    if any(entry.flag_bits & 1 for entry in entries):
        raise Unreadable(ENCRYPTED)
    return read(archive)


# ---- PDF ----

def pdf_available() -> bool:
    return importlib.util.find_spec("pypdf") is not None


def _has_image(page) -> bool:
    try:
        found = page["/Resources"]["/XObject"].values()
        return any(item.get_object().get("/Subtype") == "/Image" for item in found)
    except (KeyError, AttributeError, TypeError):  # 没有这一项
        return False


def _pdf(data: bytes) -> tuple[str, str]:
    if not pdf_available():
        raise Unreadable(NO_PDF)
    import pypdf

    reader = pypdf.PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        # 有的只限制打印、不设打开密码，用空密码就能读；要另装解密组件的也按读不了处理
        try:
            opened = reader.decrypt("")
        except Exception:
            opened = False
        if not opened:
            raise Unreadable(ENCRYPTED)
    total, out, blank, notes, page = len(reader.pages), _Output(), [], [], 0
    images = False
    try:
        for page in range(1, min(total, MAX_PDF_PAGES) + 1):
            lines = [line.strip() for line in reader.pages[page - 1].extract_text().splitlines()]
            lines = [line for line in lines if line]
            if not lines:
                blank.append(page)
                continue
            images = images or _has_image(reader.pages[page - 1])
            out.add(f"第 {page} 页：")
            for line in lines:
                out.add(line)
        if total > page:
            notes.append(f"共 {total} 页，这里只有前 {page} 页")
    except _Full:
        notes.append(f"共 {total} 页，内容太长，这里只到第 {page} 页的一部分")
    text = out.text()
    if not text:
        raise Unreadable("PDF 里没有文字，可能是扫描件，读不了")
    # 字体没带对照表时，取出来的是认不出的字符，当成内容只会误导
    if len(re.findall(r"[\ufffd\ue000-\uf8ff\x00-\x08\x0e-\x1f]", text)) > len(text) / 10:
        raise Unreadable("PDF 的字体编码特殊，取不出文字")
    if images:
        notes.append("页面里的图片没有读")
    if blank:
        shown = "、".join(str(number) for number in blank[:10]) + ("等" if len(blank) > 10 else "")
        notes.append(f"第 {shown} 页没有文字，可能是图片，没有读到")
    return text, "；".join(notes)


# ---- 入口 ----

def parse(data: bytes) -> tuple[str, str]:
    """(文字, 说明内容不完整的话)。按内容认格式，不信文件名。读不了抛 Unreadable。"""
    if data.startswith(b"PK\x03\x04"):
        text, note = _office(data)
    elif data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):  # 加密的 .docx/.xlsx 也是这种外壳
        encrypted = "EncryptedPackage".encode("utf-16-le") in data
        raise Unreadable(ENCRYPTED if encrypted else OLD_OFFICE)
    elif b"%PDF-" in data[:1024]:
        text, note = _pdf(data)
    else:
        text, note = _plain(data)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).encode("utf-8", "replace").decode("utf-8")
    if not text:
        raise Unreadable("文件里没有文字")
    return text, note


def _limit_resources() -> None:
    try:
        import resource
    except ImportError:  # Windows 没有，只靠超时
        return
    for name, value in (("RLIMIT_AS", MAX_MEMORY_BYTES), ("RLIMIT_CPU", TIMEOUT_SECONDS),
                        ("RLIMIT_FSIZE", 0), ("RLIMIT_CORE", 0)):
        try:
            resource.setrlimit(getattr(resource, name), (value, value))
        except (AttributeError, ValueError, OSError):
            pass  # 有的系统不支持其中几项


def _child() -> None:
    data = sys.stdin.buffer.read()
    _limit_resources()
    try:
        text, note = parse(data)
        result = {"text": text, "note": note}
    except Unreadable as exc:
        result = {"error": str(exc)}
    except Exception:  # 坏文件会引出各种错误；细节可能带内容，不外传
        result = {"error": DAMAGED}
    sys.stdout.write(json.dumps(result))


# 子进程只拿到这些环境变量，不含密钥
_CHILD_ENV = ("PATH", "HOME", "PYTHONPATH", "PYTHONHOME", "SYSTEMROOT", "LD_LIBRARY_PATH")


def extract(data: bytes, timeout: float = TIMEOUT_SECONDS) -> tuple[str, str]:
    """在子进程里解析，返回同 parse()。超时、内存用尽或崩溃都算读不了，不影响服务。"""
    env = {name: os.environ[name] for name in _CHILD_ENV if name in os.environ}
    try:
        done = subprocess.run(
            # -P：不把本目录放进模块搜索路径，否则 profile.py 等会盖住同名的标准库
            [sys.executable, "-P", "-B", os.path.abspath(__file__)], input=data, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=True)
        result = json.loads(done.stdout)
    except (subprocess.SubprocessError, ValueError):
        raise Unreadable(DAMAGED) from None
    if "error" in result:
        raise Unreadable(result["error"])
    return result["text"], result["note"]


if __name__ == "__main__":
    _child()
